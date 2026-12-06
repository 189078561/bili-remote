"""Multi-site CookieCloud credential synchronization for PT site publishing."""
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


_SITE_FIELDS = ("site", "nickname", "base_url", "credential_encrypted", "last_sync_at", "last_status", "last_error", "created_at", "updated_at")
_PRIMARY_FALLBACK = {"nickname": "site", "base_url": ""}
_CANONICAL_SITES = {
    "hdvideo.top": ("hdv", "HDV"),
    "www.hdvideo.top": ("hdv", "HDV"),
}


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


def _normalize_domain(value: str) -> str:
    return str(value or "").strip().strip(".").lower()


def _host_of(value: str) -> str:
    candidate = str(value or "").strip()
    if not candidate:
        return ""
    if "://" not in candidate:
        candidate = f"http://{candidate}"
    try:
        host = urlsplit(candidate).hostname or ""
    except ValueError:
        host = ""
    return str(host).strip(".").lower()


def cookie_value_to_string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return str(value).strip()
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return ""
    pairs: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        raw = item.get("value")
        value_text = json.dumps(raw, ensure_ascii=False) if not isinstance(raw, str) else raw
        value_text = str(value_text or "").strip()
        if not name or name in seen or any(char in name for char in ";\r\n\x00"):
            continue
        seen.add(name)
        pairs.append(f"{name}={value_text}")
    return "; ".join(pairs)


def _site_identifiers(site: dict[str, Any]) -> set[str]:
    identifiers: set[str] = set()
    nickname = str(site.get("nickname") or "").strip().lower()
    site_code = str(site.get("site") or "").strip().lower()
    base_url = str(site.get("base_url") or "").strip()
    for candidate in (nickname, site_code):
        if candidate and "." in candidate:
            identifiers.add(_normalize_domain(candidate))
    if base_url:
        host = _host_of(base_url)
        if host:
            identifiers.add(_normalize_domain(host))
    return identifiers


def _valid_site_code(value: str) -> bool:
    code = str(value or "").strip()
    return bool(code) and len(code) <= 80 and all(
        char.isalnum() or char in "._-" for char in code
    )


def _discovered_site(domain: str) -> tuple[str, str] | None:
    code = str(domain or "").strip().strip(".").lower()[:80]
    if not _valid_site_code(code):
        return None
    return code, code


class CookieCloudService:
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

    def _secret(self, stored: dict[str, str]) -> str:
        raw = str(stored.get("cookiecloud_e2e_password") or "")
        if not raw:
            return ""
        try:
            return str(self.secrets.decrypt_json(raw))
        except ValueError as exc:
            raise CookieCloudError(
                "credential_unreadable",
                "已保存的端到端密码无法解密，请重新填写",
            ) from exc

    def list_sites(self) -> list[dict[str, Any]]:
        rows = self.database.fetch_all(
            "SELECT * FROM pt_site_credentials ORDER BY updated_at DESC, site"
        )
        return [self._public_site(row) for row in rows]

    def _public_site(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "site": row["site"],
            "nickname": row.get("nickname") or "",
            "base_url": row.get("base_url") or "",
            "credential_configured": bool(row.get("credential_encrypted")),
            "last_sync_at": row.get("last_sync_at"),
            "last_status": row.get("last_status") or "never",
            "last_error": row.get("last_error") or "",
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        }

    def _row(self, site: str) -> dict[str, Any] | None:
        return self.database.fetch_one(
            "SELECT * FROM pt_site_credentials WHERE site=?", (site,)
        )

    def _credential_for(self, row: dict[str, Any]) -> str:
        encrypted = str(row.get("credential_encrypted") or "")
        if not encrypted:
            return ""
        try:
            return str(self.secrets.decrypt_json(encrypted) or "")
        except ValueError as exc:
            raise CookieCloudError(
                "credential_unreadable",
                "已保存的站点凭据无法解密，请重新同步",
            ) from exc

    def stored_credential(self, site: str = "") -> str:
        if site:
            row = self._row(site)
            if row is not None:
                return self._credential_for(row)
            return ""
        # 兼容旧调用：任取一个已保存凭据的站点
        rows = self.database.fetch_all(
            "SELECT * FROM pt_site_credentials WHERE credential_encrypted<>'' "
            "ORDER BY updated_at DESC, site LIMIT 1"
        )
        return self._credential_for(rows[0]) if rows else ""

    def site_names(self) -> dict[str, str]:
        return {
            row["site"]: row.get("nickname") or row["site"]
            for row in self.database.fetch_all(
                "SELECT site,nickname FROM pt_site_credentials"
            )
        }

    def status(self) -> dict[str, Any]:
        stored = self._settings()
        configured = bool(
            str(stored.get("cookiecloud_url") or "").strip()
            and str(stored.get("cookiecloud_key") or "").strip()
        )
        items = self.list_sites()
        return {
            "configured": configured,
            "updated_count": 0,
            "created_count": 0,
            "skipped_count": 0,
            "unmatched_count": 0,
            "items": items,
        }

    @staticmethod
    def _match_site(
        rows: list[dict[str, Any]], domain: str
    ) -> dict[str, Any] | None:
        for row in rows:
            if domain in _site_identifiers(row):
                return row
        return None

    def _save_discovered_site(
        self,
        site: str,
        nickname: str,
        base_url: str,
        credential: str,
    ) -> None:
        now = utc_now()
        encrypted = self.secrets.encrypt_json(credential)
        self.database.execute(
            """
            INSERT INTO pt_site_credentials(
                site,nickname,base_url,credential_encrypted,
                last_sync_at,last_status,last_error,created_at,updated_at
            ) VALUES (?,?,?,?,?,'ok',NULL,?,?)
            ON CONFLICT(site) DO UPDATE SET
                credential_encrypted=excluded.credential_encrypted,
                last_sync_at=excluded.last_sync_at,
                last_status='ok',
                last_error=NULL,
                updated_at=excluded.updated_at
            """,
            (site, nickname[:80], base_url[:500], encrypted, now, now, now),
        )

    def create_site(self, data: dict[str, Any]) -> dict[str, Any]:
        site = str(data.get("site") or "").strip()
        if not site:
            raise CookieCloudError("invalid_site", "站点标识不能为空")
        if len(site) > 80 or any(char in site for char in " ;,\r\n\t\x00"):
            raise CookieCloudError("invalid_site", "站点标识只能包含字母、数字、点号和短横线")
        if not all(char.isalnum() or char in "._-" for char in site):
            raise CookieCloudError("invalid_site", "站点标识只能包含字母、数字、点号和短横线")
        row = self._row(site)
        if row is not None:
            raise CookieCloudError("site_exists", f"站点 {site} 已存在")
        nickname = str(data.get("nickname") or "").strip()[:80] or site
        base_url = str(data.get("base_url") or "").strip()[:500]
        now = utc_now()
        self.database.execute(
            """
            INSERT INTO pt_site_credentials(
                site,nickname,base_url,credential_encrypted,
                last_status,last_error,created_at,updated_at
            ) VALUES (?,?,?,'','never',NULL,?,?)
            """,
            (site, nickname, base_url, now, now),
        )
        return self._public_site(self._row(site))

    def update_site(self, site: str, data: dict[str, Any]) -> dict[str, Any]:
        row = self._row(site)
        if row is None:
            raise CookieCloudError("site_not_found", f"站点 {site} 不存在", status=404)
        nickname = str(data.get("nickname") if data.get("nickname") is not None else row.get("nickname") or "").strip()[:80] or site
        base_url = str(data.get("base_url") if data.get("base_url") is not None else row.get("base_url") or "").strip()[:500]
        self.database.execute(
            """
            UPDATE pt_site_credentials SET nickname=?, base_url=?, updated_at=?
            WHERE site=?
            """,
            (nickname, base_url, utc_now(), site),
        )
        return self._public_site(self._row(site))

    def delete_site(self, site: str) -> None:
        row = self._row(site)
        if row is None:
            raise CookieCloudError("site_not_found", f"站点 {site} 不存在", status=404)
        self.database.execute(
            "DELETE FROM pt_site_credentials WHERE site=?", (site,)
        )

    def _save_site_result(
        self,
        site: str,
        *,
        credential: str = "",
        status: str,
        error: str | None = None,
    ) -> None:
        now = utc_now()
        encrypted = self.secrets.encrypt_json(credential) if credential else ""
        if credential:
            self.database.execute(
                """
                INSERT INTO pt_site_credentials(
                    site,credential_encrypted,last_sync_at,last_status,last_error,created_at,updated_at
                ) VALUES (?,?,?,'ok',NULL,?,?)
                ON CONFLICT(site) DO UPDATE SET
                    credential_encrypted=excluded.credential_encrypted,
                    last_sync_at=excluded.last_sync_at,
                    last_status='ok',
                    last_error=NULL,
                    updated_at=excluded.updated_at
                """,
                (site, encrypted, now, now, now),
            )
        else:
            self.database.execute(
                """
                INSERT INTO pt_site_credentials(
                    site,credential_encrypted,last_sync_at,last_status,last_error,created_at,updated_at
                ) VALUES (?,'',NULL,?,?,?,?)
                ON CONFLICT(site) DO UPDATE SET
                    last_status=excluded.last_status,
                    last_error=excluded.last_error,
                    updated_at=excluded.updated_at
                """,
                (site, status, (error or "")[:500], now, now),
            )

    def sync(self) -> dict[str, Any]:
        stored = self._settings()
        try:
            url = normalize_endpoint(stored.get("cookiecloud_url"), stored.get("cookiecloud_key"))
            password = self._secret(stored)
            timeout = max(5, min(int(stored.get("cookiecloud_timeout_seconds") or 20), 120))
            with self._client_factory(url, float(timeout)) as client:
                response = client.post(url, json={"password": password} if password else {})
        except CookieCloudError as exc:
            self._sync_failed_all(exc)
            raise
        except (ValueError, httpx.HTTPError) as exc:
            error = CookieCloudError(
                "sync_unreachable",
                f"无法读取 CookieCloud：{exc}",
                status=502,
            )
            self._sync_failed_all(error)
            raise error from exc
        if response.status_code in {401, 403}:
            error = CookieCloudError(
                "sync_auth_failed",
                "CookieCloud 拒绝了请求，请检查 KEY 和端到端密码",
                status=502,
            )
            self._sync_failed_all(error)
            raise error
        if response.status_code != 200:
            error = CookieCloudError(
                "sync_failed",
                f"CookieCloud 返回 HTTP {response.status_code}",
                status=502,
            )
            self._sync_failed_all(error)
            raise error
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            error = CookieCloudError("sync_failed", "CookieCloud 返回的数据不是有效 JSON", status=502)
            self._sync_failed_all(error)
            raise error from exc
        if not isinstance(payload, dict):
            error = CookieCloudError("sync_failed", "CookieCloud 返回的数据格式无效", status=502)
            self._sync_failed_all(error)
            raise error
        if payload.get("encrypted") and not payload.get("cookie_data"):
            error = CookieCloudError(
                "sync_decrypt_failed",
                "CookieCloud 数据仍处于加密状态，请检查端到端密码",
            )
            self._sync_failed_all(error)
            raise error
        raw_cookie_data = payload.get("cookie_data")
        if not isinstance(raw_cookie_data, dict):
            error = CookieCloudError("sync_failed", "CookieCloud 返回的 cookie_data 格式无效", status=502)
            self._sync_failed_all(error)
            raise error

        rows = self.list_sites()
        updated_count = 0
        created_count = 0
        skipped_count = 0
        matched_sites: set[str] = set()
        for domain, raw_cookies in raw_cookie_data.items():
            normalized_domain = _normalize_domain(str(domain))
            if not normalized_domain:
                continue
            credential = cookie_value_to_string(raw_cookies)
            if not credential:
                skipped_count += 1
                continue
            target = self._match_site(rows, normalized_domain)
            if target is None:
                canonical = _CANONICAL_SITES.get(normalized_domain)
                if canonical is not None:
                    target = self._row(canonical[0])
                    if target is not None:
                        site_code = str(target["site"] or "").strip()
                        self._save_site_result(
                            site_code, credential=credential, status="ok"
                        )
                        matched_sites.add(site_code)
                        updated_count += 1
                        continue
                    site_code, nickname = canonical
                    self._save_discovered_site(
                        site_code,
                        nickname,
                        f"https://{normalized_domain}",
                        credential,
                    )
                    matched_sites.add(site_code)
                    created_count += 1
                    continue
            if target is not None:
                site_code = str(target["site"] or "").strip()
                if not site_code:
                    continue
                self._save_site_result(
                    site_code, credential=credential, status="ok"
                )
                matched_sites.add(site_code)
                updated_count += 1
                continue
            discovered = _discovered_site(normalized_domain)
            if discovered is None:
                skipped_count += 1
                continue
            site_code, nickname = discovered
            self._save_discovered_site(
                site_code,
                nickname,
                f"https://{normalized_domain}",
                credential,
            )
            matched_sites.add(site_code)
            created_count += 1
        for site in rows:
            site_code = str(site["site"] or "").strip()
            if site_code and site_code not in matched_sites:
                self._save_site_result(
                    site_code,
                    status="error",
                    error="CookieCloud 中未匹配到该站点的 Cookie",
                )
        parts = [f"成功更新 {updated_count} 个站点"]
        if created_count:
            parts.append(f"自动发现 {created_count} 个新站点")
        if skipped_count:
            parts.append(f"跳过 {skipped_count} 个空 Cookie 域名")
        return {
            "updated_count": updated_count,
            "created_count": created_count,
            "skipped_count": skipped_count,
            "unmatched_count": skipped_count,
            "message": "，".join(parts),
        }

    def _sync_failed_all(self, error: CookieCloudError) -> None:
        for site in self.list_sites():
            self._save_site_result(
                str(site["site"]), status="error", error=error.message
            )
