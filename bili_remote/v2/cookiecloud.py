"""Fixed-site CookieCloud credential synchronization for HDV."""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from ..database import Database, utc_now
from ..security import SecretBox


class CookieCloudError(ValueError):
    def __init__(self, code: str, message: str, *, status: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "fields": []}


_ALIASES = ("hdv", "hdvideo.top", ".hdvideo.top", "https://hdvideo.top")


def normalize_endpoint(value: Any, key: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise CookieCloudError("not_configured", "请先在设置中填写 CookieCloud 地址和 KEY")
    if "://" not in text:
        text = f"http://{text}"
    parsed = urlsplit(text)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise CookieCloudError("invalid_endpoint", "CookieCloud 地址只支持 HTTP 或 HTTPS")
    if not parsed.hostname:
        raise CookieCloudError("invalid_endpoint", "CookieCloud 地址缺少主机名")
    if parsed.username or parsed.password:
        raise CookieCloudError("invalid_endpoint", "CookieCloud 地址不能包含用户名或密码")
    if parsed.query or parsed.fragment:
        raise CookieCloudError("invalid_endpoint", "CookieCloud 地址不能包含查询参数或片段")
    sync_key = str(key or "").strip()
    if not sync_key:
        raise CookieCloudError("not_configured", "请先在设置中填写 CookieCloud KEY")
    path = parsed.path or ""
    if "/get/" in path:
        return urlunsplit((parsed.scheme.lower(), parsed.netloc, path, "", ""))
    if path.rstrip("/").endswith("/get"):
        path = path.rstrip("/") + "/" + quote(sync_key, safe="")
    else:
        path = path.rstrip("/") + "/get/" + quote(sync_key, safe="")
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, path, "", ""))


def _matches_site(name: str) -> bool:
    candidate = str(name or "").strip().lower()
    if not candidate:
        return False
    if candidate in _ALIASES:
        return True
    try:
        host = (urlsplit(candidate if "://" in candidate else f"//{candidate}").hostname or "").lower()
    except ValueError:
        host = ""
    return host in {"hdv", "hdvideo.top"} or host.endswith(".hdvideo.top")


def cookie_header(cookie_data: Any) -> str:
    entries: list[Any] | None = None
    if isinstance(cookie_data, dict):
        for domain, values in cookie_data.items():
            if _matches_site(str(domain)) and isinstance(values, list):
                entries = values
                break
    elif isinstance(cookie_data, list):
        entries = cookie_data
    if entries is None:
        raise CookieCloudError(
            "site_credential_missing",
            "CookieCloud 中没有找到 HDV 站点凭据，请确认同步 KEY 和站点域名",
        )
    pairs: list[str] = []
    seen: set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") or "")
        if not name or name in seen or any(char in name for char in ";\r\n\x00"):
            continue
        seen.add(name)
        pairs.append(f"{name}={value}")
    if not pairs:
        raise CookieCloudError(
            "site_credential_missing",
            "CookieCloud 中的 HDV 凭据为空，请重新同步",
        )
    return "; ".join(pairs)


class CookieCloudService:
    site = "hdv"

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
        return httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": "Bili-Remote/2.0"},
        )

    def _settings(self) -> dict[str, str]:
        return self.database.get_settings()

    def _row(self) -> dict[str, Any] | None:
        return self.database.fetch_one(
            "SELECT * FROM pt_site_credentials WHERE site=?", (self.site,)
        )

    def _secret(self, stored: dict[str, str]) -> str:
        raw = str(stored.get("hdv_sync_secret") or "")
        if not raw:
            return ""
        try:
            return str(self.secrets.decrypt_json(raw))
        except ValueError as exc:
            raise CookieCloudError(
                "credential_unreadable",
                "已保存的端到端密码无法解密，请重新填写",
            ) from exc

    def status(self) -> dict[str, Any]:
        stored = self._settings()
        row = self._row() or {}
        credential = str(row.get("credential_encrypted") or "")
        return {
            "site": self.site,
            "configured": bool(
                str(stored.get("hdv_sync_url") or "").strip()
                and str(stored.get("hdv_sync_key") or "").strip()
            ),
            "credential_configured": bool(credential),
            "last_sync_at": row.get("last_sync_at"),
            "last_status": row.get("last_status") or "never",
            "last_error": row.get("last_error") or "",
            "updated_at": row.get("updated_at"),
        }

    def stored_credential(self) -> str:
        row = self._row() or {}
        encrypted = str(row.get("credential_encrypted") or "")
        if not encrypted:
            return ""
        try:
            value = self.secrets.decrypt_json(encrypted)
        except ValueError as exc:
            raise CookieCloudError(
                "credential_unreadable",
                "已保存的站点凭据无法解密，请重新同步",
            ) from exc
        return str(value or "")

    def _save_credential(self, credential: str) -> None:
        now = utc_now()
        encrypted = self.secrets.encrypt_json(credential)
        self.database.execute(
            """
            INSERT INTO pt_site_credentials(
                site,credential_encrypted,last_sync_at,last_status,last_error,updated_at
            ) VALUES (?,?,?,'ok',NULL,?)
            ON CONFLICT(site) DO UPDATE SET
                credential_encrypted=excluded.credential_encrypted,
                last_sync_at=excluded.last_sync_at,
                last_status='ok',
                last_error=NULL,
                updated_at=excluded.updated_at
            """,
            (self.site, encrypted, now, now),
        )

    def _save_error(self, error: CookieCloudError) -> None:
        now = utc_now()
        self.database.execute(
            """
            INSERT INTO pt_site_credentials(
                site,credential_encrypted,last_sync_at,last_status,last_error,updated_at
            ) VALUES (?,'',NULL,'error',?,?)
            ON CONFLICT(site) DO UPDATE SET
                last_status='error',
                last_error=excluded.last_error,
                updated_at=excluded.updated_at
            """,
            (self.site, error.message[:500], now),
        )

    def sync(self) -> str:
        stored = self._settings()
        try:
            url = normalize_endpoint(stored.get("hdv_sync_url"), stored.get("hdv_sync_key"))
            password = self._secret(stored)
            timeout = max(5, min(int(stored.get("hdv_sync_timeout_seconds") or 20), 120))
            with self._client_factory(url, float(timeout)) as client:
                response = client.post(url, json={"password": password} if password else {})
        except CookieCloudError as exc:
            self._save_error(exc)
            raise
        except (ValueError, httpx.HTTPError) as exc:
            error = CookieCloudError(
                "sync_unreachable",
                f"无法读取 CookieCloud：{exc}",
                status=502,
            )
            self._save_error(error)
            raise error from exc
        if response.status_code in {401, 403}:
            error = CookieCloudError(
                "sync_auth_failed",
                "CookieCloud 拒绝了请求，请检查 KEY 和端到端密码",
                status=502,
            )
            self._save_error(error)
            raise error
        if response.status_code != 200:
            error = CookieCloudError(
                "sync_failed",
                f"CookieCloud 返回 HTTP {response.status_code}",
                status=502,
            )
            self._save_error(error)
            raise error
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            error = CookieCloudError("sync_failed", "CookieCloud 返回的数据不是有效 JSON", status=502)
            self._save_error(error)
            raise error from exc
        if not isinstance(payload, dict):
            error = CookieCloudError("sync_failed", "CookieCloud 返回的数据格式无效", status=502)
            self._save_error(error)
            raise error
        if payload.get("encrypted") and not payload.get("cookie_data"):
            error = CookieCloudError(
                "sync_decrypt_failed",
                "CookieCloud 数据仍处于加密状态，请检查端到端密码",
            )
            self._save_error(error)
            raise error
        try:
            credential = cookie_header(payload.get("cookie_data"))
        except CookieCloudError as exc:
            self._save_error(exc)
            raise
        self._save_credential(credential)
        return credential
