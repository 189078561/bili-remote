from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from .database import Database, utc_now
from .security import SecretBox


class DownloaderError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int = 422,
        code: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


_FIELD_DEFAULTS: dict[str, Any] = {
    "name": "",
    "kind": "qbittorrent",
    "host": "",
    "username": "",
    "category": "",
    "save_path": "",
    "paused": False,
    "enabled": True,
    "is_default": False,
    "timeout_seconds": 15,
    "path_mappings": [],
}
_PUBLIC_FIELDS = tuple(_FIELD_DEFAULTS)

_QB_STATE_STATUS = {
    "uploading": "seeding",
    "stalledup": "seeding",
    "queuedup": "seeding",
    "forcedup": "seeding",
    "pausedup": "paused",
    "stoppedup": "paused",
    "downloading": "downloading",
    "stalleddl": "downloading",
    "queueddl": "downloading",
    "metadl": "downloading",
    "forceddl": "downloading",
    "pauseddl": "paused",
    "stoppeddl": "paused",
    "checkingup": "checking",
    "checkingdl": "checking",
    "checkingresume": "checking",
    "moving": "pending",
    "allocating": "pending",
    "error": "failed",
    "missingfiles": "failed",
}


def _integer(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _ratio_number(value: Any) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    return parsed if parsed >= 0 else 0.0


def _qb_state_status(state: str) -> str:
    return _QB_STATE_STATUS.get(state.strip().lower(), "unknown")


def _timestamp(value: Any) -> str:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return ""
    if seconds <= 0:
        return ""
    try:
        return datetime.fromtimestamp(seconds, UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


def _plain_text(value: Any, label: str, *, maximum: int, allow_empty: bool = True) -> str:
    text = "" if value is None else str(value).strip()
    if not allow_empty and not text:
        raise DownloaderError(f"{label}不能为空")
    if len(text) > maximum:
        raise DownloaderError(f"{label}不能超过 {maximum} 个字符")
    if any(ord(char) < 32 and char not in "\t\r\n" for char in text):
        raise DownloaderError(f"{label}包含非法字符")
    return text


def _password(value: Any) -> str:
    text = "" if value is None else str(value)
    if len(text) > 4096:
        raise DownloaderError("密码不能超过 4096 个字符")
    if "\x00" in text:
        raise DownloaderError("密码包含非法字符")
    return text


def _boolean(value: Any, label: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    raise DownloaderError(f"{label}必须是开关值")


def _timeout(value: Any) -> int:
    if isinstance(value, bool):
        raise DownloaderError("连接超时必须是数字")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise DownloaderError("连接超时必须是数字") from exc
    if parsed < 3 or parsed > 120:
        raise DownloaderError("连接超时必须在 3 到 120 秒之间")
    return parsed


def _host(value: Any) -> str:
    text = _plain_text(value, "主机地址", maximum=500, allow_empty=False)
    if any(char.isspace() for char in text):
        raise DownloaderError("主机地址不能包含空白字符")
    candidate = text if "://" in text else f"http://{text}"
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError as exc:
        raise DownloaderError("主机地址或端口无效") from exc
    if parsed.scheme.lower() not in {"http", "https"}:
        raise DownloaderError("主机地址只支持 http:// 或 https://")
    if not parsed.hostname:
        raise DownloaderError("主机地址缺少服务器名称")
    if parsed.username or parsed.password:
        raise DownloaderError("主机地址不能包含用户名或密码")
    if parsed.query or parsed.fragment:
        raise DownloaderError("主机地址不能包含查询参数或片段")

    hostname = parsed.hostname
    if ":" in hostname:
        hostname = f"[{hostname}]"
    netloc = f"{hostname}:{port}" if port is not None else hostname
    path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme.lower(), netloc, path, "", ""))


def _path_mappings(value: Any) -> list[dict[str, str]]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise DownloaderError("路径映射必须是列表")
    if len(value) > 50:
        raise DownloaderError("路径映射最多保存 50 项")
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in value:
        if not isinstance(item, dict):
            raise DownloaderError("路径映射项格式无效")
        remote = _plain_text(item.get("remote"), "下载器路径", maximum=1000)
        local = _plain_text(item.get("local"), "本地路径", maximum=1000)
        if not remote or not local:
            raise DownloaderError("路径映射的下载器路径和本地路径都不能为空")
        key = (remote, local)
        if key in seen:
            continue
        seen.add(key)
        result.append({"remote": remote, "local": local})
    return result


def _normalized(data: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    merged = {
        key: existing.get(key, default) if existing else default
        for key, default in _FIELD_DEFAULTS.items()
    }
    for key in _PUBLIC_FIELDS:
        if key in data and data[key] is not None:
            merged[key] = data[key]

    kind = _plain_text(merged["kind"], "下载器类型", maximum=40, allow_empty=False).lower()
    if kind != "qbittorrent":
        raise DownloaderError("当前只支持 qBittorrent 下载器")
    return {
        "name": _plain_text(merged["name"], "下载器名称", maximum=80, allow_empty=False),
        "kind": kind,
        "host": _host(merged["host"]),
        "username": _plain_text(merged["username"], "用户名", maximum=200),
        "category": _plain_text(merged["category"], "分类", maximum=200),
        "save_path": _plain_text(merged["save_path"], "默认保存路径", maximum=1000),
        "paused": _boolean(merged["paused"], "添加后暂停"),
        "enabled": _boolean(merged["enabled"], "启用状态"),
        "is_default": _boolean(merged["is_default"], "默认下载器"),
        "timeout_seconds": _timeout(merged["timeout_seconds"]),
        "path_mappings": _path_mappings(merged["path_mappings"]),
    }


class DownloaderService:
    def __init__(
        self,
        database: Database,
        secrets: SecretBox,
        *,
        client_factory: Callable[[str, float], httpx.Client] | None = None,
    ) -> None:
        self.database = database
        self.secrets = secrets
        self._client_factory = client_factory or self._build_client

    @staticmethod
    def _build_client(base_url: str, timeout: float) -> httpx.Client:
        base = base_url.rstrip("/") + "/"
        return httpx.Client(
            base_url=base,
            timeout=timeout,
            follow_redirects=True,
            headers={"Referer": base, "User-Agent": "Bili-Remote/1.0"},
        )

    @staticmethod
    def _stored_values(row: dict[str, Any]) -> dict[str, Any]:
        try:
            mappings = json.loads(row.get("path_mappings_json") or "[]")
        except json.JSONDecodeError:
            mappings = []
        return {
            "name": row["name"],
            "kind": row["kind"],
            "host": row["host"],
            "username": row["username"],
            "category": row["category"],
            "save_path": row["save_path"],
            "paused": bool(row["paused"]),
            "enabled": bool(row["enabled"]),
            "is_default": bool(row.get("is_default")),
            "timeout_seconds": row["timeout_seconds"],
            "path_mappings": mappings if isinstance(mappings, list) else [],
        }

    @staticmethod
    def _public(row: dict[str, Any]) -> dict[str, Any]:
        result = DownloaderService._stored_values(row)
        result.update(
            {
                "id": row["id"],
                "credential_configured": bool(row["password_encrypted"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )
        return result

    def _row(self, downloader_id: int) -> dict[str, Any]:
        row = self.database.fetch_one("SELECT * FROM downloaders WHERE id=?", (downloader_id,))
        if not row:
            raise DownloaderError("下载器不存在", status_code=404, code="not_found")
        return row

    def list(self) -> list[dict[str, Any]]:
        rows = self.database.fetch_all("SELECT * FROM downloaders ORDER BY created_at, id")
        return [self._public(row) for row in rows]

    def get(self, downloader_id: int) -> dict[str, Any]:
        return self._public(self._row(downloader_id))

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        values = _normalized(data)
        password = _password(data.get("password"))
        now = utc_now()
        with self.database.connect() as connection:
            if values["is_default"]:
                connection.execute("UPDATE downloaders SET is_default=0")
            cursor = connection.execute(
                """
                INSERT INTO downloaders(
                    name, kind, host, username, password_encrypted, category,
                    save_path, paused, enabled, is_default, timeout_seconds,
                    path_mappings_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    values["name"],
                    values["kind"],
                    values["host"],
                    values["username"],
                    self.secrets.encrypt_json(password) if password else "",
                    values["category"],
                    values["save_path"],
                    int(values["paused"]),
                    int(values["enabled"]),
                    int(values["is_default"]),
                    values["timeout_seconds"],
                    json.dumps(values["path_mappings"], ensure_ascii=False),
                    now,
                    now,
                ),
            )
            downloader_id = int(cursor.lastrowid or 0)
        return self.get(downloader_id)

    def update(self, downloader_id: int, data: dict[str, Any]) -> dict[str, Any]:
        row = self._row(downloader_id)
        values = _normalized(data, self._stored_values(row))
        encrypted_password = row["password_encrypted"]
        password = _password(data.get("password"))
        if password:
            encrypted_password = self.secrets.encrypt_json(password)
        with self.database.connect() as connection:
            if values["is_default"]:
                connection.execute(
                    "UPDATE downloaders SET is_default=0 WHERE id<>?",
                    (downloader_id,),
                )
            connection.execute(
                """
                UPDATE downloaders SET
                    name=?, kind=?, host=?, username=?, password_encrypted=?,
                    category=?, save_path=?, paused=?, enabled=?, is_default=?,
                    timeout_seconds=?, path_mappings_json=?, updated_at=?
                WHERE id=?
                """,
                (
                    values["name"],
                    values["kind"],
                    values["host"],
                    values["username"],
                    encrypted_password,
                    values["category"],
                    values["save_path"],
                    int(values["paused"]),
                    int(values["enabled"]),
                    int(values["is_default"]),
                    values["timeout_seconds"],
                    json.dumps(values["path_mappings"], ensure_ascii=False),
                    utc_now(),
                    downloader_id,
                ),
            )
        return self.get(downloader_id)

    def delete(self, downloader_id: int) -> None:
        with self.database.connect() as connection:
            cursor = connection.execute("DELETE FROM downloaders WHERE id=?", (downloader_id,))
            if cursor.rowcount != 1:
                raise DownloaderError("下载器不存在", status_code=404, code="not_found")

    def default_id(self, *, enabled_only: bool = True) -> int | None:
        clause = "WHERE enabled=1" if enabled_only else ""
        row = self.database.fetch_one(
            f"SELECT id FROM downloaders {clause} "
            "ORDER BY is_default DESC, created_at, id LIMIT 1"
        )
        return int(row["id"]) if row else None

    def add_torrent(
        self,
        downloader_id: int,
        torrent_bytes: bytes,
        filename: str,
        *,
        category: str | None = None,
        save_path: str | None = None,
        paused: bool | None = None,
    ) -> dict[str, Any]:
        if not torrent_bytes or len(torrent_bytes) > 16 * 1024 * 1024:
            raise DownloaderError("种子文件为空或超过 16 MiB")
        if not filename.lower().endswith(".torrent"):
            filename = f"{filename}.torrent"
        row = self._row(downloader_id)
        values = self._stored_values(row)
        password, login_error = self._login_password(row)
        data: dict[str, str] = {}
        selected_category = values["category"] if category is None else str(category)
        selected_path = values["save_path"] if save_path is None else str(save_path)
        selected_paused = values["paused"] if paused is None else bool(paused)
        if selected_category:
            data["category"] = selected_category
        if selected_path:
            data["savepath"] = selected_path
        data["paused"] = "true" if selected_paused else "false"
        try:
            with self._client_factory(
                values["host"], float(values["timeout_seconds"])
            ) as client:
                try:
                    self._login(client, values["username"], password)
                except DownloaderError as exc:
                    if login_error is not None and exc.code in {
                        "auth_failed",
                        "login_failed",
                        "missing_session",
                    }:
                        raise login_error from exc
                    raise
                response = client.post(
                    "api/v2/torrents/add",
                    data=data,
                    files={
                        "torrents": (
                            filename,
                            torrent_bytes,
                            "application/x-bittorrent",
                        )
                    },
                )
        except httpx.HTTPError as exc:
            raise DownloaderError(
                f"无法连接 qBittorrent：{exc}", status_code=502, code="unreachable"
            ) from exc
        body = response.text.strip()
        if response.status_code in {401, 403}:
            raise DownloaderError(
                "qBittorrent 登录失效或权限不足",
                status_code=502,
                code="auth_failed",
            )
        if response.status_code != 200:
            raise DownloaderError(
                f"qBittorrent 添加种子失败：HTTP {response.status_code}",
                status_code=502,
                code="add_failed",
            )
        if body and body.lower() not in {"ok", "ok."}:
            raise DownloaderError(
                f"qBittorrent 添加种子失败：{body[:160]}",
                status_code=502,
                code="add_failed",
            )
        return {
            "downloader_id": downloader_id,
            "filename": filename,
            "paused": selected_paused,
            "category": selected_category,
            "save_path": selected_path,
            "downloader_name": values["name"],
            "downloader_host": values["host"],
        }

    def list_torrents(
        self, downloader_id: int, *, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Return normalized torrents currently held by a qBittorrent instance."""
        row = self._row(downloader_id)
        values = self._stored_values(row)
        password, login_error = self._login_password(row)
        page_size = max(1, min(int(limit), 2000))
        try:
            with self._client_factory(
                values["host"], float(values["timeout_seconds"])
            ) as client:
                if login_error is None:
                    self._login(client, values["username"], password)
                response = client.get(
                    "api/v2/torrents/info",
                    params={
                        "sort": "added_on",
                        "reverse": "true",
                        "limit": str(page_size),
                    },
                )
        except httpx.HTTPError as exc:
            raise DownloaderError(
                f"无法连接 qBittorrent：{exc}", status_code=502, code="unreachable"
            ) from exc
        if response.status_code in {401, 403}:
            if login_error is not None:
                raise login_error
            raise DownloaderError(
                "qBittorrent 登录失效或权限不足",
                status_code=502,
                code="auth_failed",
            )
        if response.status_code != 200:
            raise DownloaderError(
                f"qBittorrent 读取种子列表失败：HTTP {response.status_code}",
                status_code=502,
                code="list_failed",
            )
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise DownloaderError(
                "qBittorrent 返回的种子列表格式无效",
                status_code=502,
                code="invalid_response",
            ) from exc
        if not isinstance(payload, list):
            raise DownloaderError(
                "qBittorrent 返回的种子列表格式无效",
                status_code=502,
                code="invalid_response",
            )

        torrents: list[dict[str, Any]] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            info_hash = str(item.get("hash") or "").strip().lower()
            if not info_hash:
                continue
            state = str(item.get("state") or "")
            added_on = item.get("added_on")
            torrents.append(
                {
                    "info_hash": info_hash,
                    "name": str(item.get("name") or ""),
                    "size_bytes": _integer(item.get("total_size") or item.get("size")),
                    "progress": _ratio_number(item.get("progress")),
                    "state": state,
                    "status": _qb_state_status(state),
                    "category": str(item.get("category") or ""),
                    "save_path": str(item.get("save_path") or ""),
                    "tracker": str(item.get("tracker") or ""),
                    "ratio": _ratio_number(item.get("ratio")),
                    "download_speed": _integer(item.get("dlspeed")),
                    "upload_speed": _integer(item.get("upspeed")),
                    "uploaded_bytes": _integer(item.get("uploaded")),
                    "added_on": _timestamp(added_on),
                    "downloader_id": downloader_id,
                    "downloader_name": values["name"],
                    "downloader_host": values["host"],
                }
            )
        return torrents

    def _decrypt_password(self, row: dict[str, Any]) -> str:
        encrypted = str(row.get("password_encrypted") or "")
        if not encrypted:
            return ""
        try:
            return self.secrets.decrypt_json(encrypted)
        except ValueError as exc:
            raise DownloaderError(
                "已保存的下载器密码无法解密，请重新填写密码",
                code="credential_unreadable",
            ) from exc

    def _login_password(
        self, row: dict[str, Any]
    ) -> tuple[str, DownloaderError | None]:
        try:
            return self._decrypt_password(row), None
        except DownloaderError as exc:
            if exc.code != "credential_unreadable":
                raise
            return "", exc

    @staticmethod
    def _login(client: httpx.Client, username: str, password: str) -> None:
        try:
            response = client.post(
                "api/v2/auth/login",
                data={"username": username, "password": password},
            )
        except httpx.HTTPError as exc:
            raise DownloaderError(
                f"无法连接 qBittorrent：{exc}", status_code=502, code="unreachable"
            ) from exc
        body = response.text.strip()
        lowered = body.lower()
        if response.status_code in {401, 403} or lowered.startswith("fails"):
            raise DownloaderError(
                "qBittorrent 登录失败，请检查用户名、密码和 IP 白名单",
                status_code=502,
                code="auth_failed",
            )
        if response.status_code != 200 or not lowered.startswith("ok"):
            detail = body[:120] if body else f"HTTP {response.status_code}"
            raise DownloaderError(
                f"qBittorrent 登录接口返回异常：{detail}",
                status_code=502,
                code="login_failed",
            )
        if not client.cookies.get("SID"):
            raise DownloaderError(
                "qBittorrent 登录成功但未返回 SID 会话，请检查 Web API 配置",
                status_code=502,
                code="missing_session",
            )

    def test_connection(self, downloader_id: int) -> dict[str, Any]:
        row = self._row(downloader_id)
        return self._test(self._stored_values(row), self._decrypt_password(row))

    def test_draft(self, data: dict[str, Any]) -> dict[str, Any]:
        fallback_password = ""
        fallback_id = data.get("id")
        if fallback_id not in {None, ""}:
            row = self._row(int(fallback_id))
            existing = self._stored_values(row)
            fallback_password = self._decrypt_password(row)
        else:
            existing = None
        values = _normalized(data, existing)
        password = _password(data.get("password")) or fallback_password
        return self._test(values, password)

    def _test(self, values: dict[str, Any], password: str) -> dict[str, Any]:
        try:
            with self._client_factory(
                values["host"], float(values["timeout_seconds"])
            ) as client:
                self._login(client, values["username"], password)
                version_response = client.get("api/v2/app/version")
                if version_response.status_code != 200:
                    raise DownloaderError(
                        f"qBittorrent 版本接口返回 HTTP {version_response.status_code}",
                        status_code=502,
                        code="version_failed",
                    )
                transfer_response = client.get("api/v2/transfer/info")
                transfer: dict[str, Any] = {}
                if transfer_response.status_code == 200:
                    try:
                        payload = transfer_response.json()
                        transfer = payload if isinstance(payload, dict) else {}
                    except (json.JSONDecodeError, ValueError):
                        transfer = {}
        except httpx.HTTPError as exc:
            raise DownloaderError(
                f"无法连接 qBittorrent：{exc}", status_code=502, code="unreachable"
            ) from exc
        version = version_response.text.strip()
        return {
            "connected": True,
            "version": version,
            "download_speed": transfer.get("dl_info_speed"),
            "upload_speed": transfer.get("up_info_speed"),
            "message": f"已连接 qBittorrent {version}".strip(),
        }
