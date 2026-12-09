from __future__ import annotations

import asyncio
import ipaddress
import json
import random
import re
import socket
import sqlite3
import time
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests

from fastapi_app.core.config import settings
from fastapi_app.core.logger import logger
from fastapi_app.core.timezone_utils import now_beijing_iso
from fastapi_app.services.comment_image_service import (
    decode_comment_templates,
    normalize_comment_templates,
)
from fastapi_app.services.outreach_scheduler import ScheduledOutreach
from myUtils.cookie_manager import cookie_manager

DB_PATH = Path(settings.DATABASE_PATH)
ERROR_DIR = Path(settings.DATA_DIR) / "logs" / "douyin_link_search_errors"
MAX_LINKS = 50
MAX_ACCOUNTS = 50
MAX_PARALLEL = 10
# Opening several browsers at once spikes memory; stagger account launches by a
# random 20-30s so only one browser starts during each interval.
BROWSER_LAUNCH_DELAY_MIN = 20.0
BROWSER_LAUNCH_DELAY_MAX = 30.0
HOME_URL = "https://www.douyin.com/"
VIDEO_URL_TEMPLATE = "https://www.douyin.com/video/{aweme_id}"
NOTE_URL_TEMPLATE = "https://www.douyin.com/note/{aweme_id}"

_SHARE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
        "Mobile/15E148 Safari/604.1"
    )
}
# Only Douyin hosts may be fetched. URLs are validated before any request and
# again after every redirect so a short link cannot bounce the backend to an
# internal service or cloud metadata endpoint.
_ALLOWED_HOST_SUFFIXES = ("douyin.com", "iesdouyin.com")
_MAX_REDIRECT_BYTES = 512 * 1024
_MAX_REDIRECTS = 5
_SHORT_LINK_TIMEOUT = (5, 8)
_LINK_CACHE: Dict[str, Tuple[str, str]] = {}
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
ACTIVE_RUN_STATUSES = {"queued", "running", "waiting_verification"}


def _is_douyin_host(host: str) -> bool:
    host = (host or "").strip().lower().strip(".")
    if not host or host == "localhost":
        return False
    if re.fullmatch(r"[\d.]+", host) or ":" in host:  # IP literal / IPv6
        return False
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in _ALLOWED_HOST_SUFFIXES)


class _HostResolutionError(ValueError):
    pass


class _BlockedAddressError(ValueError):
    pass


def _resolve_host_ips(host: str) -> List[Any]:
    """Resolve a hostname to every IPv4/IPv6 address the resolver returns."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise _HostResolutionError(f"域名解析失败：{host}") from exc
    addresses: List[Any] = []
    for info in infos:
        raw = str(info[4][0] or "").split("%")[0]
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise _HostResolutionError(f"域名解析失败：{host}")
    return addresses


def _is_public_address(address: Any) -> bool:
    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        or not address.is_global
    ):
        return False
    if address.version == 4 and str(address) == "169.254.169.254":
        return False
    return True


def _validate_resolved_ips(host: str) -> None:
    """Reject hostnames that resolve to internal/private/metadata addresses."""
    for address in _resolve_host_ips(host):
        if not _is_public_address(address):
            raise _BlockedAddressError(f"目标域名解析到不可访问地址，已拒绝：{host} -> {address}")


def _has_environment_proxy(url: str) -> bool:
    try:
        proxies = requests.utils.get_environ_proxies(url)
    except Exception:
        proxies = {}
    return bool(proxies)


def _validate_remote_url(url: str) -> str:
    """Validate scheme/host before a request is issued (SSRF guard)."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("仅支持 http/https 抖音链接")
    if not _is_douyin_host(parsed.hostname or ""):
        raise ValueError("仅支持抖音链接：v.douyin.com / douyin.com / iesdouyin.com")
    return url


def _assert_public_target(url: str) -> None:
    """Validate syntax and resolved IPs for the next HTTP hop."""
    _validate_remote_url(url)
    host = urlparse(url).hostname or ""
    try:
        _validate_resolved_ips(host)
    except _HostResolutionError:
        # If an environment proxy is configured for this URL, DNS may be
        # resolved by the proxy instead of this host; do not break that setup.
        if _has_environment_proxy(url):
            logger.warning(
                f"[DouyinLinkSearch] skip local DNS check for proxied host {host}"
            )
            return
        raise


def _id_from_url(url: str) -> Tuple[str, str]:
    """Return (aweme_id, kind) found directly in a Douyin URL."""
    match = re.search(r"/note/(\d+)", url)
    if match:
        return match.group(1), "note"
    match = re.search(r"/video/(\d+)", url)
    if match:
        return match.group(1), "video"
    match = re.search(r"(?:[?&])modal_id=(\d+)", url)
    if match:
        # Search/feed overlays carry the type in the query string.
        kind = "note" if "type=note" in url else "video"
        return match.group(1), kind
    return "", ""


def _read_limited_body(response: Any) -> str:
    """Read at most _MAX_REDIRECT_BYTES from a response, rejecting larger ones."""
    raw = getattr(response, "raw", None)
    if raw is not None and hasattr(raw, "read"):
        buffer = bytearray()
        while len(buffer) <= _MAX_REDIRECT_BYTES:
            chunk = raw.read(64 * 1024) or b""
            if not chunk:
                break
            buffer.extend(chunk)
        if len(buffer) > _MAX_REDIRECT_BYTES:
            raise ValueError("短链接响应内容过大，已拒绝解析")
        encoding = getattr(response, "encoding", None) or "utf-8"
        return bytes(buffer).decode(encoding, errors="ignore")
    text = str(getattr(response, "text", "") or "")
    if len(text.encode("utf-8")) > _MAX_REDIRECT_BYTES:
        raise ValueError("短链接响应内容过大，已拒绝解析")
    return text


def _fetch_share_page(url: str) -> Tuple[str, str]:
    """Fetch a Douyin share page, validating every redirect hop."""
    current = url
    for _ in range(_MAX_REDIRECTS):
        _assert_public_target(current)
        try:
            response = requests.get(
                current,
                allow_redirects=False,
                timeout=_SHORT_LINK_TIMEOUT,
                headers=_SHARE_HEADERS,
                stream=True,
            )
        except requests.RequestException as exc:
            raise ValueError(f"短链接解析失败：{exc}") from exc
        try:
            status = int(getattr(response, "status_code", 0) or 0)
            if status in _REDIRECT_STATUSES:
                location = ""
                try:
                    location = str((response.headers or {}).get("Location") or "")
                except Exception:
                    location = ""
                if not location:
                    raise ValueError("短链接解析失败：跳转缺少目标地址")
                current = urljoin(current, location)
                continue
            final_url = str(getattr(response, "url", "") or current)
            return final_url, _read_limited_body(response)
        finally:
            try:
                response.close()
            except Exception:
                pass
    raise ValueError("短链接解析失败：跳转次数过多")


def _extract_aweme_from_page(text: str) -> Tuple[str, str]:
    match = re.search(r'"(?:aweme_id|awemeId)"\s*:\s*"?(\d{6,})', text)
    if match:
        return match.group(1), "video"
    match = re.search(r"/(video|note)/(\d{6,})", text)
    if match:
        return match.group(2), ("note" if match.group(1) == "note" else "video")
    return "", ""


def _resolve_link_sync(url: str) -> Tuple[str, str]:
    """Resolve a short/share link to (aweme_id, kind). Blocking; use to_thread."""
    cached = _LINK_CACHE.get(url)
    if cached is not None:
        return cached
    _validate_remote_url(url)
    final_url, body = _fetch_share_page(url)
    _validate_remote_url(final_url)
    aweme_id, kind = _id_from_url(final_url)
    if not aweme_id:
        match = re.search(r"aweme_id=(\d+)", final_url)
        if match:
            aweme_id, kind = match.group(1), ("note" if "kind=note" in final_url else "video")
    if not aweme_id:
        aweme_id, kind = _extract_aweme_from_page(body)
    if not aweme_id:
        raise ValueError("短链接解析失败：未找到作品 ID")
    _LINK_CACHE[url] = (aweme_id, kind)
    return aweme_id, kind


def _prepare_link_input(value: Any) -> Tuple[str, str, str]:
    """Return (url_to_fetch, direct_aweme_id, direct_kind)."""
    text = str(value or "").strip()
    if not text:
        return "", "", ""
    if re.fullmatch(r"\d+", text):
        return "", text, "video"

    url = ""
    match = re.search(r"https?://[^\s，,。；;、）)】\]]+", text)
    if match:
        url = match.group(0)
    else:
        match = re.search(r"(?:^|/)((?:video|note)/\d+)", text)
        if match:
            url = f"https://www.douyin.com/{match.group(1)}"
        elif text.startswith("/"):
            url = f"https://www.douyin.com{text}"
        else:
            # A bare non-numeric word is not a link; report no id.
            return "", "", ""
    _validate_remote_url(url)
    aweme_id, kind = _id_from_url(url)
    if aweme_id:
        return "", aweme_id, kind
    return url, "", ""


def parse_douyin_link(value: Any) -> Tuple[str, str]:
    """Parse share text, short link, /video/ or /note/ URL into (id, kind).

    Blocking variant used by sync callers/tests; async callers should use
    ``parse_douyin_link_async`` so the FastAPI event loop is not blocked.
    """
    url, aweme_id, kind = _prepare_link_input(value)
    if aweme_id:
        return aweme_id, kind
    if not url:
        return "", ""
    return _resolve_link_sync(url)


async def parse_douyin_link_async(value: Any) -> Tuple[str, str]:
    """Async link parser: network resolution runs in a worker thread."""
    url, aweme_id, kind = _prepare_link_input(value)
    if aweme_id:
        return aweme_id, kind
    if not url:
        return "", ""
    return await asyncio.to_thread(_resolve_link_sync, url)


def canonical_link(aweme_id: str, kind: str = "video") -> str:
    template = NOTE_URL_TEMPLATE if kind == "note" else VIDEO_URL_TEMPLATE
    return template.format(aweme_id=aweme_id)


def _has_template_text(value: Any) -> bool:
    if isinstance(value, dict):
        return bool(str(value.get("text") or "").strip())
    return bool(str(value or "").strip())


def _json_list(value: Any) -> List[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def extract_aweme_id(value: Any) -> str:
    """Extract a Douyin aweme id from a link (or a bare numeric id)."""
    return parse_douyin_link(value)[0]


class DouyinLinkSearchService(ScheduledOutreach):
    """Open one Douyin video per account by searching its link on the homepage."""

    task_table = "douyin_link_search_tasks"

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._locks: Dict[str, asyncio.Lock] = {}
        self._running_tasks: Dict[int, asyncio.Task] = {}
        self._stop_flags: Dict[int, bool] = {}
        # Browsers of successful accounts stay open so the operator can inspect
        # the video page; they are closed when the run is stopped explicitly.
        self._kept_browsers: Dict[int, List[Any]] = {}
        self.ensure_schema()

    # ------------------------------------------------------------------ storage
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
        columns = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def ensure_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_link_search_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    links_json TEXT NOT NULL,
                    account_ids_json TEXT NOT NULL,
                    comment_templates_json TEXT NOT NULL DEFAULT '[]',
                    parallel_limit INTEGER NOT NULL DEFAULT 3,
                    status TEXT NOT NULL DEFAULT 'ready',
                    last_error TEXT,
                    last_run_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_link_search_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    total_count INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0,
                    stopped_reason TEXT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_link_search_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL,
                    task_id INTEGER NOT NULL,
                    account_id TEXT NOT NULL,
                    link TEXT NOT NULL,
                    aweme_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    comment_text TEXT,
                    image_paths_json TEXT,
                    cid TEXT,
                    sent_at TEXT,
                    last_error TEXT,
                    error_screenshot TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            # Lightweight migrations for databases created by earlier builds.
            self._ensure_schedule_columns(conn)
            self._ensure_column(conn, "douyin_link_search_tasks", "comment_templates_json", "TEXT NOT NULL DEFAULT '[]'")
            self._ensure_column(conn, "douyin_link_search_results", "comment_text", "TEXT")
            self._ensure_column(conn, "douyin_link_search_results", "image_paths_json", "TEXT")
            self._ensure_column(conn, "douyin_link_search_results", "cid", "TEXT")
            self._ensure_column(conn, "douyin_link_search_results", "sent_at", "TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_link_search_results_run "
                "ON douyin_link_search_results(run_id)"
            )
            conn.commit()

    # ------------------------------------------------------------------ mapping
    @staticmethod
    def _decode_task(row: sqlite3.Row, counts: Optional[sqlite3.Row] = None) -> Dict[str, Any]:
        task = dict(row)
        task["links"] = _json_list(task.pop("links_json", "[]"))
        task["account_ids"] = _json_list(task.pop("account_ids_json", "[]"))
        template_items = decode_comment_templates(task.pop("comment_templates_json", []))
        task["comment_template_items"] = template_items
        task["comment_templates"] = [item["text"] for item in template_items]
        task["parallel_limit"] = int(task.get("parallel_limit") or 1)
        if counts is not None:
            task["run_count"] = int(counts["run_count"] or 0)
            task["total_success"] = int(counts["total_success"] or 0)
            task["total_failed"] = int(counts["total_failed"] or 0)
            task["total_entered"] = int(counts["total_entered"] or 0)
            task["total_sent"] = int(counts["total_sent"] or 0)
            task["total_unconfirmed"] = int(counts["total_unconfirmed"] or 0)
        return task

    def _task_counts(self, conn: sqlite3.Connection, task_id: int) -> sqlite3.Row:
        return conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM douyin_link_search_runs WHERE task_id = ?) AS run_count,
                (SELECT COUNT(*) FROM douyin_link_search_results
                    WHERE task_id = ? AND status IN ('entered','sent','unconfirmed')) AS total_success,
                (SELECT COUNT(*) FROM douyin_link_search_results
                    WHERE task_id = ? AND status = 'failed') AS total_failed,
                (SELECT COUNT(*) FROM douyin_link_search_results
                    WHERE task_id = ? AND status = 'entered') AS total_entered,
                (SELECT COUNT(*) FROM douyin_link_search_results
                    WHERE task_id = ? AND status = 'sent') AS total_sent,
                (SELECT COUNT(*) FROM douyin_link_search_results
                    WHERE task_id = ? AND status = 'unconfirmed') AS total_unconfirmed
            """,
            (int(task_id),) * 6,
        ).fetchone()

    def _update_task(self, task_id: int, **updates: Any) -> None:
        if not updates:
            return
        updates["updated_at"] = now_beijing_iso()
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with closing(self._connect()) as conn:
            conn.execute(
                f"UPDATE douyin_link_search_tasks SET {assignments} WHERE id = ?",
                (*updates.values(), int(task_id)),
            )
            conn.commit()

    def _update_run(self, run_id: int, **updates: Any) -> None:
        if not updates:
            return
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with closing(self._connect()) as conn:
            conn.execute(
                f"UPDATE douyin_link_search_runs SET {assignments} WHERE id = ?",
                (*updates.values(), int(run_id)),
            )
            conn.commit()

    def _set_run_status_safe(self, run_id: int, status: str) -> None:
        """Update the run status unless the user already stopped the run."""
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE douyin_link_search_runs SET status = ? "
                "WHERE id = ? AND status != 'cancelled'",
                (str(status), int(run_id)),
            )
            conn.commit()

    def _update_result(self, result_id: int, **updates: Any) -> None:
        if not updates:
            return
        updates["updated_at"] = now_beijing_iso()
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with closing(self._connect()) as conn:
            conn.execute(
                f"UPDATE douyin_link_search_results SET {assignments} WHERE id = ?",
                (*updates.values(), int(result_id)),
            )
            conn.commit()

    def _result_counts(self, run_id: int) -> Dict[str, int]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN status IN ('entered','sent','unconfirmed') THEN 1 ELSE 0 END), 0) AS success,
                    COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0) AS failed
                FROM douyin_link_search_results WHERE run_id = ?
                """,
                (int(run_id),),
            ).fetchone()
        return {
            "total_count": int(row["total"] or 0),
            "success_count": int(row["success"] or 0),
            "failed_count": int(row["failed"] or 0),
        }

    # ------------------------------------------------------------------ tasks
    def list_tasks(self, *, limit: int = 200) -> Dict[str, Any]:
        bound = max(1, min(int(limit), 500))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM douyin_link_search_tasks ORDER BY id DESC LIMIT ?", (bound,)
            ).fetchall()
            tasks = [self._decode_task(row, self._task_counts(conn, row["id"])) for row in rows]
        return {"total": len(tasks), "items": tasks}

    def get_task(self, task_id: int) -> Dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM douyin_link_search_tasks WHERE id = ?", (int(task_id),)
            ).fetchone()
            if not row:
                raise ValueError("链接搜索任务不存在")
            return self._decode_task(row, self._task_counts(conn, int(task_id)))

    async def create_task(
        self,
        *,
        name: str,
        links: Iterable[str],
        account_ids: Iterable[str],
        parallel_limit: int = 3,
        comment_templates: Iterable[Any] = (),
    ) -> Dict[str, Any]:
        raw_links = [str(item or "") for item in links]
        if not raw_links:
            raise ValueError("至少需要一条有效的抖音作品链接")
        if len(raw_links) > MAX_LINKS:
            raise ValueError(f"一次最多 {MAX_LINKS} 条链接")
        semaphore = asyncio.Semaphore(5)

        async def parse_one(raw: str) -> Tuple[str, str]:
            async with semaphore:
                try:
                    return await parse_douyin_link_async(raw)
                except ValueError as exc:
                    raise ValueError(f"链接解析失败（{raw}）：{exc}") from exc

        try:
            parsed_links = await asyncio.gather(*(parse_one(raw) for raw in raw_links))
        except ValueError:
            raise
        normalized_links: List[str] = []
        seen_ids: set[str] = set()
        for aweme_id, kind in parsed_links:
            if not aweme_id:
                raise ValueError("链接格式无法识别")
            if aweme_id in seen_ids:
                continue
            seen_ids.add(aweme_id)
            normalized_links.append(canonical_link(aweme_id, kind))
        if not normalized_links:
            raise ValueError("至少需要一条有效的抖音作品链接")

        normalized_accounts: List[str] = []
        for account_id in account_ids:
            value = str(account_id or "").strip()
            if not value or value in normalized_accounts:
                continue
            account = cookie_manager.get_account_by_id(value)
            if not account:
                raise ValueError(f"账号不存在：{value}")
            if str(account.get("platform") or "").strip().lower() != "douyin":
                raise ValueError("链接搜索只能使用抖音账号")
            if not (account.get("cookie") or cookie_manager._read_cookie_file(account.get("cookie_file") or "")):
                raise ValueError(f"账号缺少有效登录状态：{value}")
            normalized_accounts.append(value)
        if not normalized_accounts:
            raise ValueError("至少选择一个抖音账号")
        if len(normalized_accounts) > MAX_ACCOUNTS:
            raise ValueError(f"一次最多选择 {MAX_ACCOUNTS} 个账号")

        parallel = max(1, min(int(parallel_limit or 1), MAX_PARALLEL, len(normalized_accounts)))
        # Browse-only tasks are allowed for link search: an empty template list
        # means "open the work and keep the window", not an error.
        template_values = [item for item in (comment_templates or []) if _has_template_text(item)]
        template_items = (
            normalize_comment_templates(
                template_values,
                max_templates=20,
                max_text_length=300,
            )
            if template_values
            else []
        )
        now = now_beijing_iso()
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                """
                INSERT INTO douyin_link_search_tasks (
                    name, links_json, account_ids_json, comment_templates_json,
                    parallel_limit, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'ready', ?, ?)
                """,
                (
                    str(name or "").strip()[:100] or "链接搜索任务",
                    json.dumps(normalized_links, ensure_ascii=False),
                    json.dumps(normalized_accounts, ensure_ascii=False),
                    json.dumps(template_items, ensure_ascii=False),
                    parallel,
                    now,
                    now,
                ),
            )
            conn.commit()
            task_id = int(cursor.lastrowid)
        return self.get_task(task_id)

    def delete_task(self, task_id: int) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            task = conn.execute("SELECT status FROM douyin_link_search_tasks WHERE id = ?", (task_id,)).fetchone()
            if task is None:
                raise ValueError("链接搜索任务不存在")
            active_run = conn.execute(
                "SELECT id FROM douyin_link_search_runs "
                "WHERE task_id = ? AND status IN (?, ?, ?) LIMIT 1",
                (
                    int(task_id),
                    "queued",
                    "running",
                    "waiting_verification",
                ),
            ).fetchone()
            if active_run is not None or str(task["status"]) in ACTIVE_RUN_STATUSES:
                raise ValueError("任务正在运行或等待人工验证，请先停止")
            conn.execute("DELETE FROM douyin_link_search_results WHERE task_id = ?", (int(task_id),))
            conn.execute("DELETE FROM douyin_link_search_runs WHERE task_id = ?", (int(task_id),))
            conn.execute("DELETE FROM douyin_link_search_tasks WHERE id = ?", (int(task_id),))

    # ------------------------------------------------------------------ runs
    def list_runs(self, task_id: int, *, limit: int = 100) -> Dict[str, Any]:
        self.get_task(task_id)
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM douyin_link_search_runs WHERE task_id = ? ORDER BY id DESC LIMIT ?",
                (int(task_id), max(1, min(int(limit), 500))),
            ).fetchall()
        return {"total": len(rows), "items": [dict(row) for row in rows]}

    def get_run(self, run_id: int) -> Dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM douyin_link_search_runs WHERE id = ?", (int(run_id),)
            ).fetchone()
        if not row:
            raise ValueError("链接搜索运行记录不存在")
        return dict(row)

    def list_results(self, run_id: int, *, limit: int = 500) -> Dict[str, Any]:
        self.get_run(run_id)
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM douyin_link_search_results WHERE run_id = ? ORDER BY id ASC LIMIT ?",
                (int(run_id), max(1, min(int(limit), 2000))),
            ).fetchall()
        return {"total": len(rows), "items": [dict(row) for row in rows]}

    def _create_run(self, task: Dict[str, Any], *, transaction: sqlite3.Connection | None = None) -> int:
        now = now_beijing_iso()
        total = len(task["links"]) * len(task["account_ids"])
        with (nullcontext(transaction) if transaction is not None else closing(self._connect())) as conn:
            cursor = conn.execute(
                """
                INSERT INTO douyin_link_search_runs (
                    task_id, status, total_count, started_at
                ) VALUES (?, 'queued', ?, ?)
                """,
                (int(task["id"]), total, now),
            )
            run_id = int(cursor.lastrowid)
            for account_id in task["account_ids"]:
                for link in task["links"]:
                    conn.execute(
                        """
                        INSERT INTO douyin_link_search_results (
                            run_id, task_id, account_id, link, aweme_id, status,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                        """,
                        (
                            run_id,
                            int(task["id"]),
                            account_id,
                            link,
                            extract_aweme_id(link),
                            now,
                            now,
                        ),
                    )
            if transaction is None:
                conn.commit()
        try:
            from fastapi_app.services import interaction_store

            for account_id in task["account_ids"]:
                for link in task["links"]:
                    aweme_id = extract_aweme_id(link)
                    if not aweme_id:
                        continue
                    interaction_store.upsert_lead(
                        platform="douyin",
                        owner_account_id=str(account_id),
                        target_user_key=f"video:{aweme_id}",
                        source="link_search",
                        source_id=aweme_id,
                        payload={"link": link, "aweme_id": aweme_id},
                    )
        except Exception as exc:  # pragma: no cover - optional lead layer
            logger.warning(f"[DouyinLinkSearch] lead ingest failed: {exc}")
        return run_id

    def recover_interrupted_runs(self) -> int:
        """Mark runs left active by a previous process as interrupted."""
        now = now_beijing_iso()
        reason = "服务重启导致任务中断"
        with closing(self._connect()) as conn:
            run_rows = conn.execute(
                "SELECT id, task_id FROM douyin_link_search_runs "
                "WHERE status IN ('queued','running','waiting_verification')"
            ).fetchall()
            if not run_rows:
                return 0
            run_ids = [int(row["id"]) for row in run_rows]
            task_ids = {int(row["task_id"]) for row in run_rows}
            run_placeholders = ",".join("?" for _ in run_ids)
            conn.execute(
                f"UPDATE douyin_link_search_runs SET status = 'failed', "
                f"stopped_reason = ?, finished_at = ? WHERE id IN ({run_placeholders})",
                (reason, now, *run_ids),
            )
            conn.execute(
                f"UPDATE douyin_link_search_results SET status = 'failed', "
                f"last_error = ?, updated_at = ? "
                f"WHERE run_id IN ({run_placeholders}) AND status = 'pending'",
                (reason, now, *run_ids),
            )
            # Keep the denormalized run counters consistent with the result
            # rows after recovery. Normally _execute_run writes these counters
            # during its finalization, but that coroutine is gone after a
            # process restart.
            for run_id in run_ids:
                conn.execute(
                    """
                    UPDATE douyin_link_search_runs
                    SET success_count = (
                            SELECT COUNT(*)
                            FROM douyin_link_search_results
                            WHERE run_id = ? AND status IN ('entered', 'sent', 'unconfirmed')
                        ),
                        failed_count = (
                            SELECT COUNT(*)
                            FROM douyin_link_search_results
                            WHERE run_id = ? AND status = 'failed'
                        )
                    WHERE id = ?
                    """,
                    (run_id, run_id, run_id),
                )
            for task_id in task_ids:
                conn.execute(
                    "UPDATE douyin_link_search_tasks SET status = 'failed', "
                    "last_error = ?, updated_at = ? "
                    "WHERE id = ? AND status IN ('queued','running','waiting_verification')",
                    (reason, now, task_id),
                )
            conn.commit()
        logger.warning(
            f"[DouyinLinkSearch] recovered {len(run_ids)} interrupted run(s) after restart"
        )
        return len(run_ids)

    async def close_task_browsers(self, task_id: int) -> None:
        """Close browser windows kept open from earlier runs of this task."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id FROM douyin_link_search_runs WHERE task_id = ?",
                (int(task_id),),
            ).fetchall()
        for row in rows:
            await self._close_kept_browsers(int(row["id"]))

    async def start_task(self, task_id: int, *, scheduled_at: str | None = None) -> Dict[str, Any]:
        task = self.get_task(task_id)

        def prepare():
            with closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                self._check_start(conn, task_id, scheduled_at, task["account_ids"])
                run_id = self._create_run(task, transaction=conn)
                conn.execute(
                    "UPDATE douyin_link_search_tasks SET status = 'queued', last_error = NULL, last_run_id = ?, "
                    "scheduled_at = NULL, schedule_error = NULL, schedule_wait_reason = NULL, updated_at = ? WHERE id = ?",
                    (run_id, now_beijing_iso(), task_id),
                )
            return {"task": self.get_task(task_id), "run": self.get_run(run_id)}

        async def execute(run_id):
            await self.close_task_browsers(task_id)
            await self._execute_run(task_id, run_id)

        return await self._start_with_account_leases(task["account_ids"], prepare, execute)

    async def stop_run(self, run_id: int) -> Dict[str, Any]:
        run = self.get_run(run_id)
        if str(run["status"]) not in {"queued", "running", "waiting_verification"}:
            raise ValueError(f"当前运行状态为 {run['status']}，不能停止")
        if self._stop_flags.get(run_id):
            raise ValueError("当前运行正在停止")
        self._stop_flags[int(run_id)] = True
        try:
            task = self._running_tasks.get(int(run_id))
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            await self._close_kept_browsers(run_id)
        finally:
            self._update_run(
                run_id,
                status="cancelled",
                stopped_reason="用户已停止链接搜索任务",
                finished_at=now_beijing_iso(),
            )
            self._update_task(int(run["task_id"]), status="ready")
            self._stop_flags.pop(run_id, None)
            self._running_tasks.pop(run_id, None)
        return self.get_run(run_id)

    # ------------------------------------------------------------------ execution
    def _lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    @staticmethod
    async def _save_error_screenshot(page: Any, prefix: str) -> str:
        if page is None:
            return ""
        try:
            ERROR_DIR.mkdir(parents=True, exist_ok=True)
            path = ERROR_DIR / f"{prefix}_{int(time.time() * 1000)}.png"
            await page.screenshot(path=str(path), full_page=False)
            return str(path)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[DouyinLinkSearch] failed to save screenshot: {exc}")
            return ""

    async def _execute_run(self, task_id: int, run_id: int) -> None:
        from fastapi_app.services.douyin_search_outreach_service import (
            douyin_search_outreach_service,
        )

        task = self.get_task(task_id)
        if str(self.get_run(run_id)["status"]) == "cancelled":
            return
        self._update_run(run_id, status="running")
        self._update_task(task_id, status="running")
        parallel = max(1, min(int(task.get("parallel_limit") or 1), len(task["account_ids"])))
        semaphore = asyncio.Semaphore(parallel)
        launch_lock = asyncio.Lock()
        launch_state = [0]

        async def run_account(account_id: str) -> None:
            async with semaphore:
                if self._stop_flags.get(run_id):
                    return
                try:
                    account = douyin_search_outreach_service._account(account_id)
                except Exception as exc:  # noqa: BLE001
                    self._fail_pending_results(run_id, account_id, str(exc), "")
                    return
                await self._run_account(
                    run_id,
                    task,
                    account,
                    douyin_search_outreach_service,
                    launch_lock=launch_lock,
                    launch_state=launch_state,
                )

        try:
            outcomes = await asyncio.gather(
                *(run_account(account_id) for account_id in task["account_ids"]),
                return_exceptions=True,
            )
            for account_id, outcome in zip(task["account_ids"], outcomes):
                if isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError):
                    logger.warning(
                        f"[DouyinLinkSearch] account={account_id} run={run_id} aborted: {outcome}"
                    )
        finally:
            self._finalize_pending_results(run_id)
            counts = self._result_counts(run_id)
            if not self._stop_flags.get(run_id) and str(self.get_run(run_id)["status"]) != "cancelled":
                self._update_run(
                    run_id,
                    status="completed",
                    success_count=counts["success_count"],
                    failed_count=counts["failed_count"],
                    finished_at=now_beijing_iso(),
                )
                self._update_task(task_id, status="ready", last_error=None)
            else:
                self._update_run(
                    run_id,
                    success_count=counts["success_count"],
                    failed_count=counts["failed_count"],
                )

    def _finalize_pending_results(self, run_id: int) -> None:
        """Any row still pending when the run ends is reported as not executed."""
        with closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE douyin_link_search_results
                SET status = 'failed',
                    last_error = COALESCE(last_error, '未执行（任务提前结束）'),
                    updated_at = ?
                WHERE run_id = ? AND status = 'pending'
                """,
                (now_beijing_iso(), int(run_id)),
            )
            conn.commit()

    def _fail_pending_results(
        self, run_id: int, account_id: str, error: str, screenshot: str
    ) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE douyin_link_search_results
                SET status = 'failed', last_error = ?, error_screenshot = ?, updated_at = ?
                WHERE run_id = ? AND account_id = ? AND status = 'pending'
                """,
                (error[:2000], screenshot or None, now_beijing_iso(), int(run_id), account_id),
            )
            conn.commit()

    async def _open_browser_staggered(
        self,
        account: Dict[str, Any],
        run_id: int,
        search_service: Any,
        *,
        account_id: str,
        launch_lock: Optional[asyncio.Lock],
        launch_state: Optional[List[int]],
    ) -> Tuple[Any, Any, Any, Dict[str, Any], str]:
        """Open one account browser, waiting 20-30s after the previous launch."""
        if launch_lock is None or launch_state is None:
            return await search_service._open_warmup_browser(account, run_id=run_id)
        async with launch_lock:
            if launch_state[0] > 0:
                delay = random.uniform(BROWSER_LAUNCH_DELAY_MIN, BROWSER_LAUNCH_DELAY_MAX)
                logger.info(
                    "[DouyinLinkSearch] stagger browser launch "
                    f"account={account_id} run={run_id} delay={delay:.1f}s"
                )
                await asyncio.sleep(delay)
            launch_state[0] += 1
            return await search_service._open_warmup_browser(account, run_id=run_id)

    async def _run_account(
        self,
        run_id: int,
        task: Dict[str, Any],
        account: Dict[str, Any],
        search_service: Any,
        *,
        launch_lock: Optional[asyncio.Lock] = None,
        launch_state: Optional[List[int]] = None,
    ) -> None:
        from fastapi_app.api.v1.account_warmup.router import (
            _close_douyin_search_video_modal,
            _current_douyin_aweme_id,
            _human_delay,
        )

        account_id = str(account.get("account_id"))
        playwright = browser = context = page = None
        entered_count = 0
        active_result_id = 0

        def log_lifecycle(event: str, result_id: int) -> None:
            logger.info(f"[DouyinLinkSearch] lifecycle run={run_id} result={result_id} event={event}")

        try:
            try:
                playwright, browser, context, _, _ = await self._open_browser_staggered(
                    account,
                    run_id,
                    search_service,
                    account_id=account_id,
                    launch_lock=launch_lock,
                    launch_state=launch_state,
                )
                context.on("close", lambda *_: log_lifecycle("context_closed", active_result_id))
                if browser is not None:
                    browser.on("disconnected", lambda *_: log_lifecycle("browser_disconnected", active_result_id))
                # Open the homepage first so the session is warm, then handle
                # every link in its own freshly opened tab.
                warm_page = await context.new_page()
                await warm_page.goto(HOME_URL, wait_until="domcontentloaded", timeout=45000)
                await _human_delay(warm_page, 1200, 2200)
                await self._dismiss_login_dialog(warm_page)
            except Exception as exc:  # noqa: BLE001 - one account must not stop the others
                self._fail_pending_results(
                    run_id, account_id, f"浏览器启动失败：{exc}", ""
                )
                return
            for row in self._account_link_rows(run_id, account_id):
                if self._stop_flags.get(run_id):
                    return
                result_id = int(row["id"])
                if str(row["status"]) != "pending":
                    continue
                active_result_id = result_id
                search_page = await context.new_page()
                search_page.on("close", lambda *_, item_id=result_id: log_lifecycle("page_closed", item_id))
                search_page.on("crash", lambda *_, item_id=result_id: log_lifecycle("page_crashed", item_id))
                entered = False
                keep_tab = False
                try:
                    try:
                        entered, error = await self._enter_video_from_home(
                            search_page,
                            str(row["link"]),
                            str(row["aweme_id"]),
                            run_id,
                            result_id,
                            account_id,
                            _human_delay,
                            _current_douyin_aweme_id,
                            _close_douyin_search_video_modal,
                        )
                    except Exception as exc:  # noqa: BLE001
                        entered, error = False, str(exc)
                    if entered:
                        entered_count += 1
                        has_templates = bool(task.get("comment_template_items"))
                        comment_status, extra = (
                            await self._comment_after_enter(
                                search_page,
                                task,
                                str(row["aweme_id"]),
                                account_id,
                                run_id,
                                result_id,
                            )
                            if has_templates
                            else ("entered", {})
                        )
                        extra_images = extra.get("image_paths") or []
                        if comment_status == "failed":
                            log_lifecycle("comment_result_failed", result_id)
                            screenshot = await self._save_error_screenshot(
                                search_page, f"run_{run_id}_result_{result_id}_failed"
                            )
                            self._update_result(
                                result_id,
                                status="failed",
                                comment_text=extra.get("comment_text"),
                                image_paths_json=json.dumps(extra_images, ensure_ascii=False),
                                last_error=str(extra.get("last_error") or "评论发送失败")[:2000],
                                error_screenshot=screenshot or None,
                            )
                            keep_tab = False
                        else:
                            self._update_result(
                                result_id,
                                status=comment_status,
                                comment_text=extra.get("comment_text"),
                                image_paths_json=json.dumps(extra_images, ensure_ascii=False),
                                cid=extra.get("cid"),
                                sent_at=extra.get("sent_at"),
                                last_error=extra.get("last_error"),
                                error_screenshot=None,
                            )
                            # "发送完成后返回": the comment tab is closed and the
                            # homepage tab stays visible. Without templates we
                            # keep the video tab open for inspection.
                            keep_tab = not has_templates
                    else:
                        screenshot = await self._save_error_screenshot(
                            search_page, f"run_{run_id}_result_{result_id}_failed"
                        )
                        self._update_result(
                            result_id,
                            status="failed",
                            last_error=error[:2000],
                            error_screenshot=screenshot or None,
                        )
                finally:
                    if not keep_tab:
                        try:
                            log_lifecycle("app_result_page_cleanup_requested", result_id)
                            await search_page.close()
                        except Exception:
                            pass
                    active_result_id = 0
        except Exception as exc:  # noqa: BLE001 - isolate one account's failure
            logger.warning(
                f"[DouyinLinkSearch] account={account_id} run={run_id} aborted: {exc}"
            )
            self._fail_pending_results(run_id, account_id, f"账号执行异常：{exc}", "")
        finally:
            # Comment tasks close their tab right after sending and must not
            # leave an extra browser window behind. Only browse-only tasks
            # (no comment templates) keep the window for inspection.
            if entered_count and not task.get("comment_template_items"):
                self._kept_browsers.setdefault(run_id, []).append(
                    (playwright, browser, context)
                )
            else:
                if context is not None or browser is not None:
                    log_lifecycle("app_account_cleanup_requested", 0)
                for closer in (context, browser):
                    try:
                        if closer is not None:
                            await closer.close()
                    except Exception:
                        pass
                try:
                    if playwright is not None:
                        await playwright.stop()
                except Exception:
                    pass

    async def _close_kept_browsers(self, run_id: int) -> None:
        kept = self._kept_browsers.pop(int(run_id), [])
        for playwright, browser, context in kept:
            logger.info(f"[DouyinLinkSearch] lifecycle run={run_id} result=0 event=app_kept_browser_cleanup_requested")
            for closer in (context, browser):
                try:
                    if closer is not None:
                        await closer.close()
                except Exception:
                    pass
            try:
                if playwright is not None:
                    await playwright.stop()
            except Exception:
                pass

    def _account_link_rows(self, run_id: int, account_id: str) -> List[Dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM douyin_link_search_results "
                "WHERE run_id = ? AND account_id = ? ORDER BY id ASC",
                (int(run_id), account_id),
            ).fetchall()
        return [dict(row) for row in rows]

    async def _enter_video_from_home(
        self,
        page: Any,
        link: str,
        aweme_id: str,
        run_id: int,
        result_id: int,
        account_id: str,
        human_delay: Any,
        current_aweme_id: Any,
        close_modal: Any,
    ) -> Tuple[bool, str]:
        from fastapi_app.core.logger import logger

        logger.info(
            f"[DouyinLinkSearch] open link run={run_id} result={result_id} "
            f"account={account_id} aweme_id={aweme_id}"
        )
        # This fresh tab behaves like typing the URL into Chrome's address bar:
        # open the link directly and verify the page really is that video.
        last_error = ""
        for attempt in range(2):
            try:
                await page.goto(link, wait_until="domcontentloaded", timeout=45000)
            except Exception as exc:  # noqa: BLE001
                last_error = f"打开链接失败：{exc}"
                if attempt == 0:
                    await human_delay(page, 800, 1500)
                    continue
                return False, last_error
            await human_delay(page, 1500, 2500)
            await self._dismiss_login_dialog(page)
            actual = ""
            for _ in range(10):
                try:
                    actual = await current_aweme_id(page)
                except Exception:
                    actual = ""
                if str(actual) == aweme_id or f"/video/{aweme_id}" in str(page.url):
                    break
                await page.wait_for_timeout(700)
            if str(actual) == aweme_id or f"/video/{aweme_id}" in str(page.url) or f"/note/{aweme_id}" in str(page.url):
                last_error = ""
                break
            last_error = f"打开的页面与目标视频不一致：期望 {aweme_id}，实际 {actual or '未识别'}"
            await human_delay(page, 800, 1500)
        if last_error:
            return False, last_error

        _, kind = _id_from_url(link)
        kind = "note" if kind == "note" or "/note/" in link else "video"
        if not await self._wait_page_content(page, kind, timeout_seconds=20):
            return False, "视频加载失败或超时"

        # Just browse the opened work for a few seconds; no like/comment/follow.
        await human_delay(page, 3000, 6000)
        return True, ""

    @staticmethod
    async def _wait_page_content(page: Any, kind: str, *, timeout_seconds: int = 20) -> bool:
        """Wait for the work content to be ready.

        Video pages must expose a ready player; image-note pages have no video
        element, so they only wait briefly for images and are never failed for
        a missing player.
        """
        deadline = time.monotonic() + timeout_seconds
        if kind == "note":
            while time.monotonic() < deadline:
                try:
                    images = await page.evaluate(
                        """() => Array.from(document.querySelectorAll('img'))
                            .filter((img) => {
                                const rect = img.getBoundingClientRect();
                                return rect.width > 120 && rect.height > 120 &&
                                    rect.bottom > 0 && rect.right > 0;
                            }).length"""
                    )
                except Exception:
                    images = 0
                if images:
                    return True
                try:
                    await page.wait_for_timeout(500)
                except Exception:
                    return True
            return True
        while time.monotonic() < deadline:
            try:
                state = await page.evaluate(
                    """() => {
                        const video = document.querySelector('video');
                        if (!video) return 'missing';
                        return (video.readyState >= 1 || (video.duration || 0) > 0 ||
                            (video.currentTime || 0) > 0) ? 'ready' : 'loading';
                    }"""
                )
            except Exception:
                state = "missing"
            if state == "ready":
                return True
            try:
                await page.wait_for_timeout(500)
            except Exception:
                return False
        return False

    @staticmethod
    async def _open_comment_tab(page: Any) -> bool:
        """Open the 评论 tab on image-note pages (right side panel)."""
        try:
            clicked = await page.evaluate(
                """() => {
                    const nodes = Array.from(document.querySelectorAll('[role="tab"], button, div, span'));
                    for (const el of nodes) {
                        const text = (el.innerText || '').trim();
                        if (!/^评论\\s*(\\(\\d+\\))?$/.test(text)) continue;
                        const rect = el.getBoundingClientRect();
                        if (rect.width < 12 || rect.height < 12) continue;
                        el.scrollIntoView({block: 'center'});
                        el.dispatchEvent(new MouseEvent('click', {bubbles: true}));
                        return text;
                    }
                    return '';
                }"""
            )
        except Exception:
            clicked = ""
        if clicked:
            try:
                await page.wait_for_timeout(1000)
            except Exception:
                pass
            return True
        return False

    @staticmethod
    async def _activate_comment_composer(page: Any) -> bool:
        """Scroll to the comment composer and click it to reveal the editor.

        Playwright's locator clicks scroll the nearest scrollable ancestor
        (the right-side panel on image-note pages) automatically, which is more
        reliable than calling scrollIntoView from page.evaluate.
        """
        for locator in (
            page.get_by_text("留下你的精彩评论吧", exact=True).last,
            page.get_by_text("发一条友好的评论吧", exact=True).last,
            page.locator(".comment-input-inner-container").last,
            page.locator(".comment-input-container").last,
        ):
            try:
                if await locator.count() < 1:
                    continue
                await locator.scroll_into_view_if_needed(timeout=5000)
                await locator.click(timeout=4000)
                await page.wait_for_timeout(700)
                return True
            except Exception:
                continue
        return False

    @staticmethod
    async def _wait_comment_composer(page: Any, *, timeout_seconds: int = 20) -> bool:
        """Wait for the inline comment composer and scroll it into view."""
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                found = await page.evaluate(
                    """() => {
                        const node = document.querySelector('.comment-input-inner-container')
                            || document.querySelector('.public-DraftEditor-content')
                            || document.querySelector('[data-e2e="comment-list"]');
                        if (!node) return false;
                        const rect = node.getBoundingClientRect();
                        if (rect.width < 20 || rect.height < 10) return false;
                        try { node.scrollIntoView({block: 'center'}); } catch (error) {}
                        return true;
                    }"""
                )
            except Exception:
                found = False
            if found:
                try:
                    await page.wait_for_timeout(600)
                except Exception:
                    pass
                return True
            try:
                await page.wait_for_timeout(500)
            except Exception:
                return False
        return False

    async def _comment_after_enter(
        self,
        page: Any,
        task: Dict[str, Any],
        aweme_id: str,
        account_id: str,
        run_id: int,
        result_id: int,
    ) -> Tuple[str, Dict[str, Any]]:
        """Send one randomly picked task comment on the opened video."""
        from fastapi_app.api.v1.account_warmup.router import (
            _douyin_comment_verification_required,
            _send_comment_in_panel,
            _wait_for_douyin_comment_verification,
        )

        templates = list(task.get("comment_template_items") or [])
        if not templates:
            return "entered", {}
        template = random.choice(templates)
        text = str(template.get("text") or "").strip()
        images = [str(path) for path in template.get("image_paths") or [] if str(path or "").strip()]
        if not text:
            return "entered", {}
        record_id = f"link_search_{run_id}_{result_id}"

        def _on_verification_state(state: str) -> None:
            self._set_run_status_safe(
                run_id,
                "waiting_verification" if state == "waiting_verification" else "running",
            )

        try:
            if await _douyin_comment_verification_required(page):
                self._set_run_status_safe(run_id, "waiting_verification")
                try:
                    completed = await _wait_for_douyin_comment_verification(
                        page, timeout_seconds=120
                    )
                finally:
                    self._set_run_status_safe(run_id, "running")
                if not completed:
                    raise RuntimeError("等待人工验证时浏览器页面被关闭")
            await self._open_comment_tab(page)
            if not await self._activate_comment_composer(page):
                if not await self._wait_comment_composer(page):
                    return "failed", {
                        "comment_text": text,
                        "image_paths": images,
                        "last_error": "评论区未加载完成",
                    }
            result = await _send_comment_in_panel(
                page,
                text,
                image_paths=images,
                account_id=account_id,
                record_id=record_id,
                wait_for_verification=True,
                verification_state_callback=_on_verification_state,
                expected_aweme_id=aweme_id,
            )
        except Exception as exc:  # noqa: BLE001
            return "failed", {
                "comment_text": text,
                "image_paths": images,
                "last_error": str(exc),
            }
        if isinstance(result, dict) and result.get("publish_unconfirmed"):
            return "unconfirmed", {
                "comment_text": text,
                "image_paths": images,
                "last_error": str(result.get("error") or "页面显示已发布但未获取 CID"),
            }
        if isinstance(result, dict) and result.get("verification_required"):
            return "failed", {
                "comment_text": text,
                "image_paths": images,
                "last_error": str(result.get("error") or "人工验证未完成"),
            }
        record = result.get("record") if isinstance(result, dict) else None
        cid = str((record or {}).get("cid") or "")
        if not cid:
            return "failed", {
                "comment_text": text,
                "image_paths": images,
                "last_error": "抖音评论未完成，未能确认评论已经发送",
            }
        return "sent", {
            "comment_text": text,
            "image_paths": images,
            "cid": cid,
            "sent_at": now_beijing_iso(),
        }

    @staticmethod
    async def _dismiss_login_dialog(page: Any) -> None:
        """Dismiss the "是否保存登录信息" dialog that blocks the homepage."""
        for text in ("取消", "保存"):
            try:
                button = page.locator(f'button:has-text("{text}")').first
                if await button.is_visible():
                    await button.click(timeout=2500)
                    await page.wait_for_timeout(800)
                    return
            except Exception:
                continue

    @staticmethod
    async def _find_search_box(page: Any, *, timeout_seconds: int = 12) -> Any:
        selectors = [
            'input[placeholder*="搜索"]',
            'input[data-e2e="searchbar-input"]',
            'input[type="search"]',
            'input[name="search"]',
            '[contenteditable="true"]',
        ]
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            for selector in selectors:
                try:
                    locator = page.locator(selector)
                    count = await locator.count()
                    for index in range(min(count, 5)):
                        candidate = locator.nth(index)
                        if await candidate.is_visible():
                            return candidate
                except Exception:
                    continue
            try:
                await page.wait_for_timeout(500)
            except Exception:
                return None
        return None

    @staticmethod
    async def _wait_target_card(page: Any, aweme_id: str, *, timeout_seconds: int = 20) -> Any:
        deadline = time.monotonic() + timeout_seconds
        selectors = [
            f'a[href*="/video/{aweme_id}"]',
            f'a[href*="modal_id={aweme_id}"]',
        ]
        while time.monotonic() < deadline:
            for selector in selectors:
                try:
                    locator = page.locator(selector)
                    count = await locator.count()
                    for index in range(count):
                        candidate = locator.nth(index)
                        if await candidate.is_visible():
                            return candidate
                except Exception:
                    continue
            try:
                await page.wait_for_timeout(1000)
            except Exception:
                return None
        return None


douyin_link_search_service = DouyinLinkSearchService()
