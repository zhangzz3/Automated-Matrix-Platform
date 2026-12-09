from __future__ import annotations

import asyncio
import json
import random
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional
from urllib.parse import unquote

from fastapi_app.core.config import settings
from fastapi_app.core.logger import logger
from fastapi_app.core.timezone_utils import now_beijing_iso
from fastapi_app.services.comment_image_service import (
    decode_comment_templates,
    normalize_comment_templates,
)
from fastapi_app.services.outreach_scheduler import ACTIVE_STATUSES, ScheduledOutreach
from myUtils.cookie_manager import cookie_manager
from myUtils.playwright_context_factory import create_context_with_policy
from utils.playwright_provider import async_playwright


DB_PATH = Path(settings.DATABASE_PATH)
ERROR_DIR = Path(settings.DATA_DIR) / "logs" / "douyin_search_outreach_errors"
MAX_KEYWORDS = 20
MAX_TEMPLATES = 20
MAX_COMMENT_LENGTH = 300
MAX_VIDEOS_PER_KEYWORD = 30
MAX_SEND_PER_RUN = 20
MAX_DAILY_SEND_LIMIT = 50


def _json_list(value: Any) -> List[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _extract_aweme_id(value: Any) -> str:
    text = unquote(str(value or ""))
    if re.fullmatch(r"\d+", text.strip()):
        return text.strip()
    match = re.search(r"/video/(\d+)", text)
    if match:
        return match.group(1)
    match = re.search(r"(?:[?&]|^)modal_id=(\d+)", text)
    return match.group(1) if match else ""


async def _is_douyin_image_post(page: Any) -> bool:
    """Return True when the open search detail is an image note, not a video."""
    try:
        return bool(await page.evaluate(
            """() => {
                const inDetail = /[?&]modal_id=/.test(location.href) ||
                    location.pathname.indexOf('/note/') >= 0;
                if (!inDetail) return false;
                const visible = (node) => {
                    const rect = node.getBoundingClientRect();
                    return rect.width > 120 && rect.height > 120 &&
                        rect.bottom > 0 && rect.right > 0;
                };
                const videos = Array.from(document.querySelectorAll('video'));
                if (videos.length) return false;
                return Array.from(document.querySelectorAll('img')).some((img) => {
                    const src = img.currentSrc || img.src || '';
                    const marker = `${img.alt || ''} ${img.className || ''}`.toLowerCase();
                    if (!src || marker.indexOf('avatar') >= 0 || marker.indexOf('user') >= 0) {
                        return false;
                    }
                    return visible(img);
                });
            }"""
        ))
    except Exception as exc:
        logger.warning(f"[DouyinSearchOutreach] image post probe failed: {exc}")
        return False


async def _douyin_autoplay_switch_state(page: Any) -> Optional[Dict[str, Any]]:
    """Locate the click point for the player's 连播 (auto-play next) toggle.

    The switch sits immediately to the LEFT of the 连播 text. Matching by class
    or sibling order is unreliable (other switches such as 清屏 share the same
    bar), so the label is used as the anchor and the closest element on its left
    is clicked. Falls back to the label itself when no pill is found.
    """
    try:
        state = await page.evaluate(
            """() => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const visible = (el) => {
                    if (!el || !el.getBoundingClientRect) return false;
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.visibility !== 'hidden' && style.display !== 'none' &&
                        Number(style.opacity || 1) > 0.05 && rect.width >= 8 && rect.height >= 8 &&
                        rect.bottom > 0 && rect.right > 0 && rect.top < height && rect.left < width;
                };
                const textOf = (el) => (el.innerText || el.textContent || '').replace(/\\s+/g, '');
                const label = Array.from(document.querySelectorAll('div,span,button,label'))
                    .filter(visible)
                    .find((el) => {
                        const rect = el.getBoundingClientRect();
                        return textOf(el) === '连播' && rect.left > width * 0.4 && rect.top > height * 0.55;
                    });
                if (!label) return { found: false };

                const lr = label.getBoundingClientRect();
                const candidates = [];
                const scopes = [label.parentElement, label.parentElement?.parentElement].filter(Boolean);
                for (const root of scopes) {
                    for (const el of Array.from(root.querySelectorAll('*'))) {
                        if (el === label || el.contains(label) || !visible(el)) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width < 14 || r.width > 120 || r.height < 8 || r.height > 50) continue;
                        const gap = lr.left - r.right;
                        if (gap < -8 || gap > 70) continue;
                        const overlap = Math.min(r.bottom, lr.bottom) - Math.max(r.top, lr.top);
                        if (overlap < Math.min(r.height, lr.height) * 0.5) continue;
                        candidates.push({ rect: r, gap });
                    }
                }
                candidates.sort((a, b) => a.gap - b.gap || b.rect.width - a.rect.width);
                const target = candidates[0]?.rect || null;
                return {
                    found: true,
                    hasSwitch: Boolean(target),
                    cls: target ? String(target.className || '') : '',
                    x: target ? target.left + target.width / 2 : lr.left + lr.width / 2,
                    y: target ? target.top + target.height / 2 : lr.top + lr.height / 2
                };
            }"""
        )
        return state if isinstance(state, dict) else None
    except Exception as exc:
        logger.warning(f"[DouyinSearchOutreach] autoplay probe failed: {exc}")
        return None


async def _ensure_douyin_autoplay_off(page: Any) -> bool:
    """Click the 连播 (auto-play next) toggle once.

    Douyin enables auto-play-next by default on every session, so the workflow
    does not read the switch state: it taps the toggle once when the first work
    of a run is opened and never touches it again.
    """
    state = await _douyin_autoplay_switch_state(page)
    if not state or not state.get("found"):
        logger.info("[DouyinSearchOutreach] 连播 switch not found on this page")
        return False
    x = float(state.get("x") or 0)
    y = float(state.get("y") or 0)
    try:
        await page.mouse.click(x, y)
    except Exception as exc:  # noqa: BLE001 - best effort only
        logger.warning(f"[DouyinSearchOutreach] autoplay click failed: {exc}")
        return False
    logger.info(
        "[DouyinSearchOutreach] 连播 toggle clicked once "
        f"has_switch={state.get('hasSwitch')} at=({round(x)},{round(y)})"
    )
    return True


class DouyinSearchOutreachService(ScheduledOutreach):
    """Independent search-and-comment workflow built on the Douyin warmup browser path."""

    task_table = "douyin_search_outreach_tasks"

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._locks: Dict[str, asyncio.Lock] = {}
        self._running_tasks: Dict[int, asyncio.Task] = {}
        # Auto-play is a per-session toggle: check it once on the first opened
        # work instead of clicking it for every video (clicking an already-off
        # switch would turn it back on).
        self._autoplay_handled_runs: set[int] = set()
        self.ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def ensure_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_search_outreach_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    keywords_json TEXT NOT NULL,
                    comment_templates_json TEXT NOT NULL,
                    max_videos_per_keyword INTEGER NOT NULL DEFAULT 10,
                    send_count_per_run INTEGER NOT NULL DEFAULT 3,
                    daily_send_limit INTEGER NOT NULL DEFAULT 5,
                    status TEXT NOT NULL DEFAULT 'ready',
                    last_error TEXT,
                    last_error_screenshot TEXT,
                    last_run_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_search_outreach_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    account_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'running',
                    requested_count INTEGER NOT NULL,
                    candidate_count INTEGER NOT NULL DEFAULT 0,
                    selected_count INTEGER NOT NULL DEFAULT 0,
                    sent_count INTEGER NOT NULL DEFAULT 0,
                    unconfirmed_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0,
                    current_keyword TEXT,
                    outbound_ip TEXT,
                    stopped_reason TEXT,
                    last_error TEXT,
                    error_screenshot TEXT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES douyin_search_outreach_tasks(id) ON DELETE CASCADE
                )
                """
            )
            self._ensure_schedule_columns(conn)
            run_columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(douyin_search_outreach_runs)").fetchall()
            }
            if "unconfirmed_count" not in run_columns:
                conn.execute(
                    "ALTER TABLE douyin_search_outreach_runs "
                    "ADD COLUMN unconfirmed_count INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_search_outreach_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL,
                    task_id INTEGER NOT NULL,
                    account_id TEXT NOT NULL,
                    keyword TEXT NOT NULL,
                    aweme_id TEXT NOT NULL,
                    video_url TEXT NOT NULL,
                    title TEXT,
                    author_name TEXT,
                    comment_text TEXT NOT NULL,
                    image_paths_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    cid TEXT,
                    outbound_record_id INTEGER,
                    last_error TEXT,
                    error_screenshot TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    sent_at TEXT,
                    UNIQUE(run_id, aweme_id),
                    FOREIGN KEY(run_id) REFERENCES douyin_search_outreach_runs(id) ON DELETE CASCADE,
                    FOREIGN KEY(task_id) REFERENCES douyin_search_outreach_tasks(id) ON DELETE CASCADE
                )
                """
            )
            result_columns = {
                str(row["name"])
                for row in conn.execute(
                    "PRAGMA table_info(douyin_search_outreach_results)"
                ).fetchall()
            }
            if "image_paths_json" not in result_columns:
                conn.execute(
                    "ALTER TABLE douyin_search_outreach_results "
                    "ADD COLUMN image_paths_json TEXT NOT NULL DEFAULT '[]'"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_douyin_search_outreach_tasks_account ON douyin_search_outreach_tasks(account_id, status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_douyin_search_outreach_runs_task ON douyin_search_outreach_runs(task_id, started_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_douyin_search_outreach_runs_account ON douyin_search_outreach_runs(account_id, status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_douyin_search_outreach_results_run ON douyin_search_outreach_results(run_id, status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_douyin_search_outreach_results_account_aweme ON douyin_search_outreach_results(account_id, aweme_id, status)"
            )
            # No asyncio task survives a backend restart. Reconcile unfinished
            # records so they cannot permanently block a new task for the account.
            now = now_beijing_iso()
            conn.execute(
                """
                UPDATE douyin_search_outreach_runs
                SET status = 'failed', stopped_reason = '服务重启后运行已停止',
                    last_error = COALESCE(last_error, '服务重启后运行已停止'),
                    finished_at = COALESCE(finished_at, ?), updated_at = ?
                WHERE status IN ('queued', 'running', 'waiting_verification')
                """,
                (now, now),
            )
            conn.execute(
                """
                UPDATE douyin_search_outreach_tasks
                SET status = 'failed', last_error = '服务重启后运行已停止', updated_at = ?
                WHERE status IN ('queued', 'running', 'waiting_verification')
                """,
                (now,),
            )
            conn.commit()

    def _lock(self, key: str) -> asyncio.Lock:
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    @staticmethod
    def _normalize_keywords(values: Iterable[Any]) -> List[str]:
        items: List[str] = []
        seen: set[str] = set()
        for value in values:
            item = str(value or "").strip()
            if not item or item in seen:
                continue
            if len(item) > 50:
                raise ValueError("单个关键词不能超过50个字符")
            seen.add(item)
            items.append(item)
        if not items:
            raise ValueError("至少需要一个搜索关键词")
        if len(items) > MAX_KEYWORDS:
            raise ValueError(f"关键词最多支持{MAX_KEYWORDS}个")
        return items

    @staticmethod
    def _normalize_templates(values: Iterable[Any]) -> List[Dict[str, Any]]:
        return normalize_comment_templates(
            values,
            max_templates=MAX_TEMPLATES,
            max_text_length=MAX_COMMENT_LENGTH,
        )

    def _account(self, account_id: str) -> Dict[str, Any]:
        account = cookie_manager.get_account_by_id(str(account_id or "").strip())
        if not account:
            raise ValueError("抖音账号不存在")
        if str(account.get("platform") or "").strip().lower() != "douyin":
            raise ValueError("搜索引流只能使用抖音账号")
        cookie_file = account.get("cookie_file") or account.get("cookieFile")
        storage_state = account.get("cookie") or cookie_manager._read_cookie_file(cookie_file or "")
        if not storage_state:
            raise ValueError("抖音账号缺少有效登录状态，请重新登录")
        return dict(account)

    @staticmethod
    def _storage_state(account: Dict[str, Any]) -> Any:
        storage_state = account.get("cookie") or cookie_manager._read_cookie_file(
            account.get("cookie_file") or account.get("cookieFile") or ""
        )
        if not storage_state:
            raise ValueError("账号 Cookie 不存在或无法读取")
        return storage_state

    def create_task(
        self,
        *,
        name: str,
        account_id: str,
        keywords: Iterable[Any],
        comment_templates: Iterable[Any],
        max_videos_per_keyword: int = 10,
        send_count_per_run: int = 3,
        daily_send_limit: int = 5,
    ) -> Dict[str, Any]:
        normalized_name = str(name or "").strip()
        if not normalized_name:
            raise ValueError("任务名称不能为空")
        normalized_keywords = self._normalize_keywords(keywords)
        normalized_templates = self._normalize_templates(comment_templates)
        self._account(account_id)
        max_videos = max(1, min(int(max_videos_per_keyword), MAX_VIDEOS_PER_KEYWORD))
        per_run = max(1, min(int(send_count_per_run), MAX_SEND_PER_RUN))
        daily_limit = max(1, min(int(daily_send_limit), MAX_DAILY_SEND_LIMIT))
        if per_run > daily_limit:
            raise ValueError("单次发送数量不能超过每日发送上限")
        now = now_beijing_iso()
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                """
                INSERT INTO douyin_search_outreach_tasks (
                    name, account_id, keywords_json, comment_templates_json,
                    max_videos_per_keyword, send_count_per_run, daily_send_limit,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?)
                """,
                (
                    normalized_name,
                    str(account_id).strip(),
                    json.dumps(normalized_keywords, ensure_ascii=False),
                    json.dumps(normalized_templates, ensure_ascii=False),
                    max_videos,
                    per_run,
                    daily_limit,
                    now,
                    now,
                ),
            )
            conn.commit()
            task_id = int(cursor.lastrowid)
        return self.get_task(task_id)

    def delete_task(self, task_id: int) -> None:
        with closing(self._connect()) as conn, conn:
            changed = conn.execute(
                "DELETE FROM douyin_search_outreach_tasks WHERE id = ? AND status NOT IN (?, ?, ?)",
                (task_id, *ACTIVE_STATUSES),
            ).rowcount
            if not changed:
                if conn.execute("SELECT 1 FROM douyin_search_outreach_tasks WHERE id = ?", (task_id,)).fetchone() is None:
                    raise ValueError("抖音搜索引流任务不存在")
                raise ValueError("任务正在运行，不能删除")

    def _decode_task(self, row: sqlite3.Row) -> Dict[str, Any]:
        task = dict(row)
        task["keywords"] = _json_list(task.pop("keywords_json", []))
        template_items = decode_comment_templates(task.pop("comment_templates_json", []))
        task["comment_template_items"] = template_items
        task["comment_templates"] = [item["text"] for item in template_items]
        with closing(self._connect()) as conn:
            counts = conn.execute(
                """
                SELECT COUNT(*) AS run_count,
                       SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END) AS running_count,
                       SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_count,
                       COALESCE(SUM(sent_count), 0) AS total_sent_count
                FROM douyin_search_outreach_runs WHERE task_id = ?
                """,
                (int(task["id"]),),
            ).fetchone()
        for key in ("run_count", "running_count", "completed_count", "total_sent_count"):
            task[key] = int((counts[key] if counts else 0) or 0)
        task["daily_sent_count"] = self._daily_sent_count(int(task["id"]))
        task["daily_remaining"] = max(0, int(task["daily_send_limit"]) - int(task["daily_sent_count"]))
        return task

    def list_tasks(self, *, limit: int = 200) -> Dict[str, Any]:
        bound = max(1, min(int(limit), 500))
        with closing(self._connect()) as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM douyin_search_outreach_tasks").fetchone()[0] or 0)
            rows = conn.execute(
                "SELECT * FROM douyin_search_outreach_tasks ORDER BY id DESC LIMIT ?",
                (bound,),
            ).fetchall()
        return {"total": total, "items": [self._decode_task(row) for row in rows]}

    def get_task(self, task_id: int) -> Dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM douyin_search_outreach_tasks WHERE id = ?",
                (int(task_id),),
            ).fetchone()
        if not row:
            raise ValueError("抖音搜索引流任务不存在")
        return self._decode_task(row)

    def list_runs(self, task_id: int, *, limit: int = 100) -> Dict[str, Any]:
        self.get_task(task_id)
        bound = max(1, min(int(limit), 500))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM douyin_search_outreach_runs WHERE task_id = ? ORDER BY id DESC LIMIT ?",
                (int(task_id), bound),
            ).fetchall()
        return {"total": len(rows), "items": [dict(row) for row in rows]}

    def list_results(self, run_id: int, *, limit: int = 200) -> Dict[str, Any]:
        self.get_run(run_id)
        bound = max(1, min(int(limit), 1000))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM douyin_search_outreach_results WHERE run_id = ? ORDER BY id ASC LIMIT ?",
                (int(run_id), bound),
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["image_paths"] = _json_list(item.pop("image_paths_json", []))
            items.append(item)
        return {"total": len(items), "items": items}

    def _result_status_counts(self, run_id: int) -> Dict[str, int]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_count,
                    COALESCE(SUM(CASE WHEN status = 'sent' THEN 1 ELSE 0 END), 0) AS sent_count,
                    COALESCE(SUM(CASE WHEN status = 'published_unconfirmed' THEN 1 ELSE 0 END), 0) AS unconfirmed_count,
                    COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0) AS failed_count
                FROM douyin_search_outreach_results
                WHERE run_id = ?
                """,
                (int(run_id),),
            ).fetchone()
        return {
            "total_count": int((row["total_count"] if row else 0) or 0),
            "sent_count": int((row["sent_count"] if row else 0) or 0),
            "unconfirmed_count": int((row["unconfirmed_count"] if row else 0) or 0),
            "failed_count": int((row["failed_count"] if row else 0) or 0),
        }

    def _set_task_status(
        self,
        task_id: int,
        status: str,
        *,
        last_run_id: Optional[int] = None,
        error: Optional[str] = None,
        screenshot: Optional[str] = None,
    ) -> None:
        assignments = ["status = ?", "last_error = ?", "last_error_screenshot = ?", "updated_at = ?"]
        values: List[Any] = [status, error, screenshot, now_beijing_iso()]
        if last_run_id is not None:
            assignments.append("last_run_id = ?")
            values.append(int(last_run_id))
        values.append(int(task_id))
        with closing(self._connect()) as conn:
            conn.execute(
                f"UPDATE douyin_search_outreach_tasks SET {', '.join(assignments)} WHERE id = ?",
                values,
            )
            conn.commit()

    def _create_run(self, conn: sqlite3.Connection, task: Dict[str, Any], requested_count: int) -> int:
        now = now_beijing_iso()
        cursor = conn.execute(
            """
            INSERT INTO douyin_search_outreach_runs (
                task_id, account_id, status, requested_count, started_at, updated_at
            ) VALUES (?, ?, 'queued', ?, ?, ?)
            """,
            (int(task["id"]), str(task["account_id"]), int(requested_count), now, now),
        )
        return int(cursor.lastrowid)

    def _update_run(self, run_id: int, **updates: Any) -> None:
        if not updates:
            return
        updates["updated_at"] = now_beijing_iso()
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with closing(self._connect()) as conn:
            conn.execute(
                f"UPDATE douyin_search_outreach_runs SET {assignments} WHERE id = ?",
                (*updates.values(), int(run_id)),
            )
            conn.commit()

    def get_run(self, run_id: int) -> Dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM douyin_search_outreach_runs WHERE id = ?",
                (int(run_id),),
            ).fetchone()
        if not row:
            raise ValueError("抖音搜索引流运行记录不存在")
        return dict(row)

    def _create_result(
        self,
        run_id: int,
        task: Dict[str, Any],
        video: Dict[str, Any],
        comment_text: str,
        image_paths: Iterable[Any] = (),
    ) -> int:
        now = now_beijing_iso()
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                """
                INSERT INTO douyin_search_outreach_results (
                    run_id, task_id, account_id, keyword, aweme_id, video_url,
                    title, author_name, comment_text, image_paths_json,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    int(run_id),
                    int(task["id"]),
                    str(task["account_id"]),
                    str(video["keyword"]),
                    str(video["aweme_id"]),
                    str(video["video_url"]),
                    str(video.get("title") or ""),
                    str(video.get("author_name") or ""),
                    comment_text,
                    json.dumps([str(path) for path in image_paths if str(path or "").strip()], ensure_ascii=False),
                    now,
                    now,
                ),
            )
            conn.commit()
            result_id = int(cursor.lastrowid)
        try:
            from fastapi_app.services import interaction_store

            author_key = str(video.get("author_id") or video.get("author_sec_uid") or video.get("author_name") or "").strip()
            target_key = f"author:{author_key}" if author_key else f"video:{video.get('aweme_id')}"
            interaction_store.upsert_lead(
                platform="douyin",
                owner_account_id=str(task["account_id"]),
                target_user_key=target_key,
                nickname=str(video.get("author_name") or ""),
                source="search_outreach",
                source_id=str(video.get("aweme_id") or ""),
                content=comment_text,
                payload={"keyword": video.get("keyword"), "aweme_id": video.get("aweme_id"), "video_url": video.get("video_url")},
            )
        except Exception as exc:  # pragma: no cover - optional lead layer
            logger.warning(f"[DouyinSearchOutreach] lead ingest failed: {exc}")
        return result_id

    def _update_result(self, result_id: int, **updates: Any) -> None:
        if not updates:
            return
        updates["updated_at"] = now_beijing_iso()
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with closing(self._connect()) as conn:
            conn.execute(
                f"UPDATE douyin_search_outreach_results SET {assignments} WHERE id = ?",
                (*updates.values(), int(result_id)),
            )
            conn.commit()

    def _daily_sent_count(self, task_id: int) -> int:
        """Count comments sent today by this task (task-level daily quota).

        The daily limit belongs to the task, not the account: comments sent by
        other tasks or by the comment module do not consume this task's quota.
        """
        today = now_beijing_iso()[:10]
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) FROM douyin_search_outreach_results
                WHERE task_id = ? AND status IN ('sent', 'published_unconfirmed')
                  AND COALESCE(sent_at, created_at) LIKE ?
                """,
                (int(task_id), f"{today}%"),
            ).fetchone()
        return int(row[0] or 0) if row else 0

    def _already_commented_on_video(self, account_id: str, aweme_id: str) -> bool:
        with closing(self._connect()) as conn:
            tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
            if "douyin_outbound_comments" in tables:
                row = conn.execute(
                    """
                    SELECT 1 FROM douyin_outbound_comments
                    WHERE account_id = ? AND aweme_id = ? AND comment_type = 'comment'
                      AND status != 'deleted'
                    LIMIT 1
                    """,
                    (str(account_id), str(aweme_id)),
                ).fetchone()
                if row:
                    return True
            row = conn.execute(
                """
                SELECT 1 FROM douyin_search_outreach_results
                WHERE account_id = ? AND aweme_id = ?
                  AND status IN ('sent', 'published_unconfirmed')
                LIMIT 1
                """,
                (str(account_id), str(aweme_id)),
            ).fetchone()
        return bool(row)

    async def _save_error_screenshot(self, page: Any, prefix: str) -> str:
        if page is None:
            return ""
        try:
            ERROR_DIR.mkdir(parents=True, exist_ok=True)
            path = ERROR_DIR / f"{prefix}_{int(time.time())}.png"
            await page.screenshot(path=str(path), full_page=True)
            return str(path)
        except Exception as exc:
            logger.warning(f"[DouyinSearchOutreach] failed to save screenshot: {exc}")
            return ""

    async def _open_warmup_browser(
        self,
        account: Dict[str, Any],
        *,
        run_id: int,
    ) -> tuple[Any, Any, Any, Dict[str, Any], str]:
        from fastapi_app.api.v1.account_warmup.router import (
            _build_warmup_launch_kwargs,
            _resolve_warmup_network,
            _verify_warmup_browser_outbound_ip,
        )

        account_id = str(account.get("account_id") or "").strip()
        storage_state = self._storage_state(account)
        network = _resolve_warmup_network("douyin", account_id)
        launch_kwargs = _build_warmup_launch_kwargs()
        if network.get("proxy"):
            launch_kwargs["proxy"] = network["proxy"]
        disable_proxy = network.get("mode") != "bound_proxy"

        playwright = await async_playwright().start()
        browser = context = None
        try:
            browser, context, fingerprint, _ = await create_context_with_policy(
                playwright,
                platform="douyin",
                account_id=account_id,
                headless=False,
                storage_state=storage_state,
                force_ephemeral=True,
                allow_shared_browser=True,
                launch_kwargs=launch_kwargs,
                disable_proxy=disable_proxy,
                ignore_policy_proxy=True,
                enable_fingerprint_init_script=False,
                enable_stealth_init_script=False,
                require_fingerprint=True,
            )
            outbound_ip = ""
            if not fingerprint or not fingerprint.get("device_id"):
                raise RuntimeError("账号稳定指纹生成失败，已停止搜索引流")
            outbound_ip = await _verify_warmup_browser_outbound_ip(
                browser,
                network,
                f"search_outreach_{run_id}",
                platform="douyin",
            )
            return playwright, browser, context, network, outbound_ip
        except BaseException:
            for resource in (context, browser):
                if resource is not None:
                    try:
                        await resource.close()
                    except Exception:
                        logger.debug("搜索引流浏览器启动失败后的清理异常")
            await playwright.stop()
            raise

    @staticmethod
    def _normalize_candidates(raw_items: Iterable[Dict[str, Any]], keyword: str) -> List[Dict[str, Any]]:
        normalized: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            aweme_id = _extract_aweme_id(raw.get("aweme_id") or raw.get("video_url") or raw.get("url"))
            if not aweme_id or aweme_id in seen:
                continue
            title = str(raw.get("title") or raw.get("desc") or "").strip()
            seen.add(aweme_id)
            normalized.append(
                {
                    "aweme_id": aweme_id,
                    "video_url": f"https://www.douyin.com/video/{aweme_id}",
                    "title": title[:500],
                    "author_name": str(raw.get("author_name") or raw.get("author") or "").strip()[:120],
                    "keyword": str(raw.get("keyword") or keyword).strip()[:100],
                }
            )
        return normalized

    async def _collect_search_cards(self, page: Any, keyword: str) -> List[Dict[str, Any]]:
        raw = await page.evaluate(
            r"""
            (keyword) => {
                const clean = (value) => String(value || '').replace(/\s+/g, ' ').trim();
                const idFrom = (href) => {
                    const text = decodeURIComponent(String(href || ''));
                    return text.match(/\/video\/(\d+)/)?.[1] || text.match(/[?&]modal_id=(\d+)/)?.[1] || '';
                };
                const items = [];
                const seen = new Set();
                for (const anchor of document.querySelectorAll('a[href*="/video/"], a[href*="modal_id="]')) {
                    const href = anchor.href || anchor.getAttribute('href') || '';
                    const awemeId = idFrom(href);
                    if (!awemeId || seen.has(awemeId)) continue;
                    seen.add(awemeId);
                    let card = anchor;
                    for (let depth = 0; depth < 6 && card.parentElement; depth += 1) {
                        const parent = card.parentElement;
                        const text = clean(parent.innerText || parent.textContent || '');
                        if (text.length >= 8 && text.length <= 600 && parent.querySelector('img,video,canvas')) card = parent;
                        else if (depth >= 2) break;
                    }
                    const image = card.querySelector('img');
                    const author = card.querySelector('a[href*="/user/"], [data-e2e*="user"], [class*="author"], [class*="user"]');
                    const text = clean(card.innerText || card.textContent || anchor.innerText || '');
                    items.push({
                        aweme_id: awemeId,
                        video_url: `https://www.douyin.com/video/${awemeId}`,
                        title: text.slice(0, 500),
                        author_name: clean(author?.innerText || ''),
                        cover_url: image?.currentSrc || image?.src || '',
                        keyword,
                    });
                }
                return items;
            }
            """,
            keyword,
        )
        return self._normalize_candidates(raw if isinstance(raw, list) else [], keyword)

    @staticmethod
    def _choose_candidates(candidates: Iterable[Dict[str, Any]], maximum: int) -> List[Dict[str, Any]]:
        """Randomly choose candidates and distribute initial picks across keywords."""
        by_keyword: Dict[str, List[Dict[str, Any]]] = {}
        for candidate in candidates:
            keyword = str(candidate.get("keyword") or "").strip()
            if keyword:
                by_keyword.setdefault(keyword, []).append(candidate)
        for items in by_keyword.values():
            random.shuffle(items)
        keywords = list(by_keyword)
        random.shuffle(keywords)
        selected: List[Dict[str, Any]] = []
        while keywords and len(selected) < maximum:
            remaining: List[str] = []
            for keyword in keywords:
                if len(selected) >= maximum:
                    break
                items = by_keyword[keyword]
                if items:
                    selected.append(items.pop())
                if items:
                    remaining.append(keyword)
            random.shuffle(remaining)
            keywords = remaining
        return selected

    async def _open_search_candidate_video(
        self,
        page: Any,
        video: Dict[str, Any],
        *,
        fallback_offset: int,
        manage_autoplay: bool = False,
    ) -> bool:
        """Open the exact collected search card and reject any target mismatch."""
        from fastapi_app.api.v1.account_warmup.router import (
            _close_douyin_search_video_modal,
            _current_douyin_aweme_id,
            _dismiss_douyin_overlays,
            _human_delay,
        )

        aweme_id = str(video.get("aweme_id") or "").strip()
        if not aweme_id:
            return False
        _ = fallback_offset
        selectors = [
            f'a[href*="/video/{aweme_id}"]',
            f'a[href*="modal_id={aweme_id}"]',
        ]
        for attempt in range(2):
            for selector in selectors:
                try:
                    locator = page.locator(selector)
                    count = await locator.count()
                    if count <= 0:
                        continue
                    target = None
                    for candidate_index in range(count):
                        candidate = locator.nth(candidate_index)
                        try:
                            if not await candidate.is_visible():
                                continue
                        except Exception:
                            # Keep compatibility with lightweight test doubles
                            # that do not expose visibility checks.
                            pass
                        target = candidate
                        break
                    if target is None:
                        continue
                    try:
                        await target.scroll_into_view_if_needed(timeout=1500)
                    except Exception:
                        pass
                    await _human_delay(page, 250, 1000)
                    await target.click(timeout=2500)
                    await _human_delay(page, 2200, 4500)
                    # The first visit shows a "滚动鼠标…我知道了" guide that covers
                    # the whole control bar, so it must be dismissed before the
                    # 连播 toggle can be clicked.
                    await _dismiss_douyin_overlays(page)
                    if manage_autoplay:
                        # Only the first opened work of a run touches this
                        # session toggle; clicking it for every video would
                        # switch auto-play back on when it is already off.
                        try:
                            size = page.viewport_size or {"width": 1280, "height": 720}
                            await page.mouse.move(
                                int(size["width"] * 0.8),
                                int(size["height"] * 0.9),
                            )
                        except Exception:
                            pass
                        await _human_delay(page, 300, 800)
                        clicked = await _ensure_douyin_autoplay_off(page)
                        if not clicked:
                            await _human_delay(page, 600, 1200)
                            await _ensure_douyin_autoplay_off(page)
                    actual_aweme_id = await _current_douyin_aweme_id(page)
                    if actual_aweme_id == aweme_id:
                        return True
                    logger.warning(
                        "[DouyinSearchOutreach] exact search-card click opened a different video "
                        f"expected={aweme_id} actual={actual_aweme_id or 'missing'} "
                        f"attempt={attempt + 1}/2"
                    )
                    current_url = str(getattr(page, "url", "") or "")
                    if "/search/" in current_url and "modal_id=" in current_url:
                        await _close_douyin_search_video_modal(page)
                    break
                except Exception:
                    continue
            if attempt == 0:
                await _human_delay(page, 500, 1200)
        logger.warning(
            "[DouyinSearchOutreach] exact search-card target is unavailable; "
            f"skip instead of opening another video expected={aweme_id}"
        )
        return False

    async def _return_to_keyword_search(self, page: Any, keyword: str, run_id: int) -> None:
        from fastapi_app.api.v1.account_warmup.router import (
            _close_douyin_search_video_modal,
            _is_douyin_video_page,
            _nudge_search_results,
            _wait_for_douyin_search_videos_loaded,
        )

        current_url = str(getattr(page, "url", "") or "")
        still_on_video = await _is_douyin_video_page(page)
        if "/search/" in current_url and "modal_id=" in current_url:
            if not await _close_douyin_search_video_modal(page):
                raise RuntimeError(f"观看后无法关闭视频弹层并返回搜索结果：{keyword}")
        elif "/search/" not in current_url or keyword not in unquote(current_url):
            go_back = getattr(page, "go_back", None)
            if not still_on_video or not callable(go_back):
                raise RuntimeError(f"观看后无法返回原搜索结果页：{keyword}")
            await go_back(wait_until="domcontentloaded", timeout=45000)
            await _human_delay(page, 1000, 2200)
            returned_url = str(getattr(page, "url", "") or "")
            if "/search/" not in returned_url or keyword not in unquote(returned_url):
                raise RuntimeError(f"浏览器返回后未恢复原关键词搜索页：{keyword}")
        else:
            raise RuntimeError(f"当前页面不是可继续浏览的原关键词搜索页：{keyword}")
        loaded = await _wait_for_douyin_search_videos_loaded(page, timeout_ms=45000)
        if not loaded:
            await _nudge_search_results(page)
            loaded = await _wait_for_douyin_search_videos_loaded(page, timeout_ms=30000)
        if not loaded:
            raise RuntimeError(f"返回搜索页后视频列表加载失败：{keyword}")

    async def _restore_selected_video(
        self,
        page: Any,
        video: Dict[str, Any],
        run_id: int,
        *,
        attempts: int = 2,
    ) -> bool:
        """Recover the selected search video if the modal advanced to another item."""
        from fastapi_app.api.v1.account_warmup.router import (
            _current_douyin_aweme_id,
            _nudge_search_results,
            _wait_for_douyin_search_videos_loaded,
        )

        expected_aweme_id = str(video.get("aweme_id") or "").strip()
        keyword = str(video.get("keyword") or "").strip()
        if not expected_aweme_id or not keyword:
            return False

        for attempt in range(max(1, attempts)):
            actual_aweme_id = await _current_douyin_aweme_id(page)
            if actual_aweme_id == expected_aweme_id:
                return True
            if attempt + 1 >= max(1, attempts):
                break

            try:
                current_url = str(getattr(page, "url", "") or "")
                if "/search/" in current_url and "modal_id=" not in current_url:
                    loaded = await _wait_for_douyin_search_videos_loaded(page, timeout_ms=30000)
                    if not loaded:
                        await _nudge_search_results(page)
                        loaded = await _wait_for_douyin_search_videos_loaded(page, timeout_ms=20000)
                    if not loaded:
                        raise RuntimeError("原关键词搜索结果未加载")
                else:
                    await self._return_to_keyword_search(page, keyword, run_id)
                opened = await self._open_search_candidate_video(
                    page,
                    video,
                    fallback_offset=0,
                )
                if not opened:
                    raise RuntimeError("未能重新打开任务选中的视频")
            except Exception as exc:
                logger.warning(
                    "[DouyinSearchOutreach] selected video restore failed "
                    f"run={run_id} keyword={keyword} expected={expected_aweme_id} "
                    f"attempt={attempt + 1}/{max(1, attempts)}: {exc}"
                )

        return (await _current_douyin_aweme_id(page)) == expected_aweme_id

    async def _browse_keyword_videos(
        self,
        page: Any,
        keyword: str,
        candidates: List[Dict[str, Any]],
        run_id: int,
        *,
        selected_aweme_ids: Optional[set[str]] = None,
        selected_callback: Optional[Callable[[Any, Dict[str, Any]], Awaitable[Dict[str, Any]]]] = None,
    ) -> int:
        """Browse this keyword's candidates and comment while the selected video is open."""
        from fastapi_app.api.v1.account_warmup.router import (
            _human_delay,
            _watch_with_natural_motion,
        )

        if not candidates:
            return 0
        browse_pool = list(candidates)
        random.shuffle(browse_pool)
        browse_count = len(browse_pool)
        viewed_count = 0
        for index, video in enumerate(browse_pool[:browse_count]):
            try:
                if str(self.get_run(run_id).get("status")) == "cancelled":
                    break
            except ValueError:
                # Keep this helper usable in isolated tests that only exercise
                # the browser sequence without creating a database run.
                pass
            self._update_run(run_id, current_keyword=keyword)
            manage_autoplay = run_id not in self._autoplay_handled_runs
            opened = await self._open_search_candidate_video(
                page,
                video,
                fallback_offset=index,
                manage_autoplay=manage_autoplay,
            )
            if manage_autoplay:
                # The toggle is a session setting: check it on the first work
                # of the run, never again for the following videos.
                self._autoplay_handled_runs.add(run_id)
            if not opened:
                logger.warning(
                    "[DouyinSearchOutreach] search result video open failed "
                    f"run={run_id} keyword={keyword} aweme_id={video.get('aweme_id')}"
                )
                continue

            is_image_post = await _is_douyin_image_post(page)
            if is_image_post:
                logger.info(
                    "[DouyinSearchOutreach] image post opened; commenting without video watch "
                    f"run={run_id} keyword={keyword} aweme_id={video.get('aweme_id')}"
                )

            viewed_count += 1
            aweme_id = str(video.get("aweme_id") or "")
            is_selected = bool(
                selected_callback and aweme_id in (selected_aweme_ids or set())
            )
            if is_image_post:
                # Image notes have no player; short dwell keeps the send quick.
                await _human_delay(page, 400, 900)
            else:
                await _human_delay(page, 1500, 3200)
                await _watch_with_natural_motion(page, random.randint(5, 10))
                # Search-result video modals are vertically paged feeds. A wheel
                # event here can switch the modal to another aweme before the
                # selected callback sends the comment. Keep the natural motion
                # inside _watch_with_natural_motion, but never page the modal.
                await _human_delay(page, 700, 1800)

            if is_selected:
                # The page is still the exact video opened above. Send here so
                # the selected video is never searched or watched a second time.
                selected_outcome = await selected_callback(page, video)
                if selected_outcome.get("sent") or selected_outcome.get("publish_unconfirmed"):
                    # Do not leave the work immediately after commenting; keep
                    # the result on screen for a moment before moving on.
                    await _human_delay(page, 2000, 5000)
                if selected_outcome.get("stop_run"):
                    break
            await self._return_to_keyword_search(page, keyword, run_id)
            if index < browse_count - 1:
                await _human_delay(page, 900, 2200)
        return viewed_count

    async def _collect_candidates(
        self,
        page: Any,
        task: Dict[str, Any],
        run_id: int,
        *,
        requested_count: Optional[int] = None,
        selected_callback: Optional[Callable[[Any, Dict[str, Any]], Awaitable[Dict[str, Any]]]] = None,
        execution_state: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        from fastapi_app.api.v1.account_warmup.router import (
            _human_delay,
            _nudge_search_results,
            _search_douyin_keyword,
            _wait_for_douyin_search_videos_loaded,
        )

        keywords = list(task["keywords"])
        random.shuffle(keywords)
        candidates: List[Dict[str, Any]] = []
        seen_aweme_ids: set[str] = set()
        remaining_to_select = max(0, int(requested_count or 0))
        for keyword_index, keyword in enumerate(keywords):
            if execution_state and execution_state.get("stop"):
                break
            self._update_run(run_id, current_keyword=keyword)
            if not await _search_douyin_keyword(page, keyword, record_id=f"search_outreach_{run_id}"):
                raise RuntimeError(f"抖音搜索页打开失败：{keyword}")
            await _wait_for_douyin_search_videos_loaded(page, timeout_ms=45000)
            collected: List[Dict[str, Any]] = []
            for index in range(random.randint(2, 4)):
                collected.extend(await self._collect_search_cards(page, keyword))
                if len(self._normalize_candidates(collected, keyword)) >= int(task["max_videos_per_keyword"]):
                    break
                if index < 3:
                    await _nudge_search_results(page)
            keyword_candidates = self._normalize_candidates(collected, keyword)[: int(task["max_videos_per_keyword"])]
            keyword_candidates = [
                candidate
                for candidate in keyword_candidates
                if str(candidate["aweme_id"]) not in seen_aweme_ids
                and not self._already_commented_on_video(
                    str(task["account_id"]),
                    str(candidate["aweme_id"]),
                )
            ]
            seen_aweme_ids.update(str(candidate["aweme_id"]) for candidate in keyword_candidates)

            selected_aweme_ids: set[str] = set()
            if selected_callback:
                # Reserve the remaining send quota for the remaining keywords.
                # The keyword order is shuffled above, so the spread stays random
                # while each selected item is handled in the current browse loop.
                remaining_keyword_slots = max(1, len(keywords) - keyword_index)
                quota = min(
                    len(keyword_candidates),
                    max(0, (remaining_to_select + remaining_keyword_slots - 1) // remaining_keyword_slots),
                )
                if quota:
                    selected = self._choose_candidates(keyword_candidates, quota)
                    selected_aweme_ids = {str(candidate["aweme_id"]) for candidate in selected}
                    remaining_to_select -= len(selected)

            await self._browse_keyword_videos(
                page,
                keyword,
                keyword_candidates,
                run_id,
                selected_aweme_ids=selected_aweme_ids,
                selected_callback=selected_callback,
            )
            candidates.extend(keyword_candidates)
            await _human_delay(page, 900, 2200)

        unique: Dict[str, Dict[str, Any]] = {}
        for candidate in candidates:
            unique.setdefault(str(candidate["aweme_id"]), candidate)
        return [
            candidate
            for candidate in unique.values()
        ]

    async def _send_selected_video(
        self,
        page: Any,
        *,
        run_id: int,
        result_id: int,
        task: Dict[str, Any],
        video: Dict[str, Any],
        comment_text: str,
        image_paths: Iterable[Any] = (),
    ) -> Dict[str, Any]:
        from fastapi_app.api.v1.account_warmup.router import (
            _douyin_comment_publish_ui_confirmed,
            _douyin_comment_verification_required,
            _current_douyin_aweme_id,
            _human_delay,
            _open_comment_panel,
            _send_comment_in_panel,
            _wait_for_douyin_comment_verification,
        )

        self._update_result(result_id, status="sending", attempts=1, last_error=None, error_screenshot=None)
        try:
            # This method is called by _browse_keyword_videos while the exact
            # selected search-result video is already open. Never search again.
            expected_aweme_id = str(video.get("aweme_id") or "").strip()
            actual_aweme_id = await _current_douyin_aweme_id(page)
            if not expected_aweme_id:
                raise RuntimeError(
                    "目标视频与任务选中视频不一致，已停止发送："
                    f"期望 {expected_aweme_id or '缺失'}，实际 {actual_aweme_id or '未识别'}"
                )
            if actual_aweme_id != expected_aweme_id:
                restored = await self._restore_selected_video(page, video, run_id)
                if not restored:
                    raise RuntimeError(
                        "目标视频与任务选中视频不一致，已停止发送："
                        f"期望 {expected_aweme_id}，实际 {actual_aweme_id or '未识别'}"
                    )
                actual_aweme_id = await _current_douyin_aweme_id(page)
                if actual_aweme_id != expected_aweme_id:
                    raise RuntimeError(
                        "目标视频恢复后仍不一致，已停止发送："
                        f"期望 {expected_aweme_id}，实际 {actual_aweme_id or '未识别'}"
                    )
            logger.info(
                "[DouyinSearchOutreach] opened selected video from search modal "
                f"run={run_id} keyword={video.get('keyword')} aweme_id={video.get('aweme_id')}"
            )
            await _human_delay(page, 800, 1800)
            if await _douyin_comment_verification_required(page):
                self._update_run(run_id, status="waiting_verification")
                if not await _wait_for_douyin_comment_verification(page, timeout_seconds=120):
                    raise RuntimeError("等待人工验证时浏览器页面被关闭，未能完成验证")
                self._update_run(run_id, status="running")
            actual_aweme_id = await _current_douyin_aweme_id(page)
            if actual_aweme_id != expected_aweme_id:
                raise RuntimeError(
                    "浏览期间视频已切换，已停止发送："
                    f"期望 {expected_aweme_id}，实际 {actual_aweme_id or '未识别'}"
                )
            if not await _open_comment_panel(page, record_id=f"search_outreach_{run_id}_{result_id}"):
                raise RuntimeError("目标视频评论面板无法打开")
            actual_aweme_id = await _current_douyin_aweme_id(page)
            if actual_aweme_id != expected_aweme_id:
                raise RuntimeError(
                    "打开评论区后视频已切换，已停止发送："
                    f"期望 {expected_aweme_id}，实际 {actual_aweme_id or '未识别'}"
                )
            result = await _send_comment_in_panel(
                page,
                comment_text,
                image_paths=list(image_paths),
                account_id=str(task["account_id"]),
                record_id=f"search_outreach_{run_id}_{result_id}",
                wait_for_verification=True,
                verification_state_callback=lambda status: self._update_run(run_id, status=status),
                expected_aweme_id=expected_aweme_id,
            )
            if isinstance(result, dict) and result.get("target_mismatch"):
                raise RuntimeError(str(result.get("error") or "评论发送前视频校验失败"))
            if isinstance(result, dict) and result.get("publish_unconfirmed"):
                error = str(result.get("error") or "页面显示评论已发布，但未获取 CID")
                screenshot = await self._save_error_screenshot(
                    page,
                    f"run_{run_id}_result_{result_id}_unconfirmed",
                )
                self._update_result(
                    result_id,
                    status="published_unconfirmed",
                    last_error=error,
                    error_screenshot=screenshot or None,
                )
                return {
                    "sent": False,
                    "publish_unconfirmed": True,
                    "error": error,
                    "screenshot": screenshot,
                }
            if isinstance(result, dict) and result.get("verification_required"):
                raise RuntimeError(
                    str(
                        result.get("error")
                        or "抖音评论需要人工验证，未能确认评论发布结果"
                    )
                )
            if isinstance(result, dict) and result.get("image_upload_failed"):
                raise RuntimeError(
                    str(result.get("error") or "抖音评论图片上传失败，未点击发送")
                )
            record = result.get("record") if isinstance(result, dict) else None
            if not isinstance(record, dict) or not str(record.get("cid") or "").strip():
                raise RuntimeError("抖音评论未完成，未能确认评论已经发送")
            sent_at = now_beijing_iso()
            self._update_result(
                result_id,
                status="sent",
                cid=str(record["cid"]),
                outbound_record_id=record.get("id"),
                sent_at=sent_at,
                last_error=None,
                error_screenshot=None,
            )
            return {"sent": True, "cid": str(record["cid"])}
        except Exception as exc:
            error = str(exc)[:2000]
            # A captcha can show up after the click, when the earlier check
            # already passed. Do not fail/close while it is on screen: wait for
            # the operator to finish it, then record the result as unconfirmed
            # instead of retrying or reporting a hard failure.
            try:
                if await _douyin_comment_verification_required(page):
                    self._update_run(run_id, status="waiting_verification")
                    if not await _wait_for_douyin_comment_verification(page, timeout_seconds=120):
                        raise
                    self._update_run(run_id, status="running")
                    await _human_delay(page, 1000, 2000)
                    ui_confirmed = await _douyin_comment_publish_ui_confirmed(page)
                    screenshot = await self._save_error_screenshot(
                        page, f"run_{run_id}_result_{result_id}_unconfirmed"
                    )
                    message = (
                        "人工验证已完成，页面显示评论已发布，但未能确认 CID；已停止后续发送，等待人工确认"
                        if ui_confirmed
                        else "人工验证已完成，但未能确认评论是否发布；已停止后续发送，请人工确认"
                    )
                    self._update_result(
                        result_id,
                        status="published_unconfirmed",
                        last_error=message,
                        error_screenshot=screenshot or None,
                    )
                    return {
                        "sent": False,
                        "publish_unconfirmed": True,
                        "error": message,
                        "screenshot": screenshot,
                    }
            except Exception:  # noqa: BLE001 - keep the original failure path
                pass
            screenshot = await self._save_error_screenshot(page, f"run_{run_id}_result_{result_id}")
            self._update_result(
                result_id,
                status="failed",
                last_error=error,
                error_screenshot=screenshot or None,
            )
            return {"sent": False, "error": error, "screenshot": screenshot}

    def _prepare_run(self, task_id: int, *, scheduled_at: str | None = None) -> tuple[Dict[str, Any], int]:
        task = self.get_task(task_id)
        account_id = str(task["account_id"])
        self._account(account_id)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._check_start(conn, task_id, scheduled_at, (account_id,))
            daily_sent = self._daily_sent_count(task_id)
            remaining = max(0, int(task["daily_send_limit"]) - daily_sent)
            if remaining <= 0:
                raise ValueError(f"已达到该任务每日最多发送 {task['daily_send_limit']} 条的限制")
            run_id = self._create_run(conn, task, min(int(task["send_count_per_run"]), remaining))
            conn.execute(
                "UPDATE douyin_search_outreach_tasks SET status = 'queued', last_error = NULL, "
                "last_error_screenshot = NULL, last_run_id = ?, scheduled_at = NULL, schedule_error = NULL, "
                "schedule_wait_reason = NULL, updated_at = ? WHERE id = ?",
                (run_id, now_beijing_iso(), task_id),
            )
        return task, run_id

    async def start_task(self, task_id: int, *, scheduled_at: str | None = None) -> Dict[str, Any]:
        account_id = str(self.get_task(task_id)["account_id"])

        def prepare():
            _, run_id = self._prepare_run(task_id, scheduled_at=scheduled_at)
            return {"task": self.get_task(task_id), "run": self.get_run(run_id)}

        async def execute(run_id):
            await self._execute_run(task_id, run_id)

        return await self._start_with_account_leases((account_id,), prepare, execute)

    async def stop_run(self, run_id: int) -> Dict[str, Any]:
        run = self.get_run(run_id)
        if str(run["status"]) not in {"queued", "running", "waiting_verification"}:
            raise ValueError(f"当前运行状态为 {run['status']}，不能停止")
        now = now_beijing_iso()
        self._update_run(
            run_id,
            status="cancelled",
            stopped_reason="用户已停止搜索引流任务",
            finished_at=now,
            current_keyword=None,
        )
        self._set_task_status(int(run["task_id"]), "ready", last_run_id=run_id, error=None, screenshot=None)
        background_task = self._running_tasks.get(int(run_id))
        if background_task and not background_task.done():
            background_task.cancel()
            await asyncio.gather(background_task, return_exceptions=True)
        self._running_tasks.pop(int(run_id), None)
        return self.get_run(run_id)

    async def run_task(self, task_id: int) -> Dict[str, Any]:
        account_id = str(self.get_task(task_id)["account_id"])
        async with self._account_leases((account_id,)):
            _, run_id = self._prepare_run(task_id)
            return await self._execute_run(task_id, run_id)

    async def _execute_run(self, task_id: int, run_id: int) -> Dict[str, Any]:
        task = self.get_task(task_id)
        account_id = str(task["account_id"])
        async with self._lock(f"account:{account_id}"):
            current_run = self.get_run(run_id)
            if str(current_run["status"]) == "cancelled":
                return {"task": self.get_task(task_id), "run": current_run, "results": self.list_results(run_id)}
            self._update_run(run_id, status="running")
            self._set_task_status(task_id, "running", last_run_id=run_id, error=None, screenshot=None)
            task = self.get_task(task_id)
            account = self._account(account_id)
            requested_count = int(current_run["requested_count"])

            playwright = browser = context = page = None
            sent_count = 0
            unconfirmed_count = 0
            failed_count = 0
            candidate_count = 0
            selected_count = 0
            stopped_reason = ""
            run_error = ""
            run_screenshot = ""
            try:
                playwright, browser, context, _, outbound_ip = await self._open_warmup_browser(account, run_id=run_id)
                self._update_run(run_id, outbound_ip=outbound_ip or None)
                page = await context.new_page()

                execution_state: Dict[str, Any] = {
                    "sent_count": 0,
                    "unconfirmed_count": 0,
                    "failed_count": 0,
                    "selected_count": 0,
                    "stop": False,
                    "stopped_reason": "",
                    "last_error": "",
                    "screenshot": "",
                }

                async def send_selected_from_current_video(
                    current_page: Any,
                    video: Dict[str, Any],
                ) -> Dict[str, Any]:
                    if self._daily_sent_count(int(task["id"])) >= int(task["daily_send_limit"]):
                        execution_state["stop"] = True
                        execution_state["stopped_reason"] = (
                            f"已达到该任务每日最多发送 {task['daily_send_limit']} 条的限制"
                        )
                        return {"sent": False, "stop_run": True}

                    template = random.choice(task["comment_template_items"])
                    comment_text = str(template["text"])
                    image_paths = list(template.get("image_paths") or [])
                    result_id = self._create_result(
                        run_id,
                        task,
                        video,
                        comment_text,
                        image_paths,
                    )
                    execution_state["selected_count"] += 1
                    outcome = await self._send_selected_video(
                        current_page,
                        run_id=run_id,
                        result_id=result_id,
                        task=task,
                        video=video,
                        comment_text=comment_text,
                        image_paths=image_paths,
                    )
                    if outcome.get("sent"):
                        execution_state["sent_count"] += 1
                        return outcome
                    if outcome.get("publish_unconfirmed"):
                        execution_state["unconfirmed_count"] += 1
                        execution_state["screenshot"] = str(outcome.get("screenshot") or "")
                        execution_state["stopped_reason"] = (
                            "页面显示评论已发布，但未获取 CID；已停止后续发送并计入当日额度，"
                            "请根据现场截图人工确认"
                        )
                    else:
                        execution_state["failed_count"] += 1
                        execution_state["last_error"] = str(outcome.get("error") or "发送失败")
                        execution_state["screenshot"] = str(outcome.get("screenshot") or "")
                        execution_state["stopped_reason"] = "发送失败，已停止后续自动发送，请处理失败原因后再继续"
                    execution_state["stop"] = True
                    return {**outcome, "stop_run": True}

                candidates = await self._collect_candidates(
                    page,
                    task,
                    run_id,
                    requested_count=requested_count,
                    selected_callback=send_selected_from_current_video,
                    execution_state=execution_state,
                )
                candidate_count = len(candidates)
                sent_count = int(execution_state["sent_count"])
                unconfirmed_count = int(execution_state["unconfirmed_count"])
                failed_count = int(execution_state["failed_count"])
                selected_count = int(execution_state["selected_count"])
                run_error = str(execution_state["last_error"] or "")
                run_screenshot = str(execution_state["screenshot"] or "")
                self._update_run(run_id, candidate_count=candidate_count, selected_count=selected_count, current_keyword=None)
                stopped_reason = str(execution_state["stopped_reason"] or "")
                if not selected_count and not stopped_reason:
                    stopped_reason = "当前搜索结果没有可发送的未重复视频"

                if str(self.get_run(run_id)["status"]) == "cancelled":
                    return {
                        "task": self.get_task(task_id),
                        "run": self.get_run(run_id),
                        "results": self.list_results(run_id),
                    }

                final_status = "failed" if failed_count else "completed"
                self._update_run(
                    run_id,
                    status=final_status,
                    candidate_count=candidate_count,
                    selected_count=selected_count,
                    sent_count=sent_count,
                    unconfirmed_count=unconfirmed_count,
                    failed_count=failed_count,
                    stopped_reason=stopped_reason or None,
                    last_error=run_error or None,
                    error_screenshot=run_screenshot or None,
                    finished_at=now_beijing_iso(),
                    current_keyword=None,
                )
                self._set_task_status(
                    task_id,
                    "failed" if failed_count else "ready",
                    last_run_id=run_id,
                    error=run_error or None,
                    screenshot=run_screenshot or None,
                )
            except asyncio.CancelledError:
                counts = self._result_status_counts(run_id)
                # stop_run() has already persisted the cancelled state. Only
                # refresh counters so a late cancellation cannot hide a sent result.
                self._update_run(
                    run_id,
                    candidate_count=candidate_count,
                    selected_count=selected_count,
                    sent_count=counts["sent_count"],
                    unconfirmed_count=counts["unconfirmed_count"],
                    failed_count=counts["failed_count"],
                    current_keyword=None,
                )
                raise
            except Exception as exc:
                run_error = str(exc)[:2000]
                # Counters are normally persisted at the end of the run; if the
                # browser disappears right after a successful send, recompute
                # them from the result rows so completed work is not lost.
                counts = self._result_status_counts(run_id)
                sent_count = counts["sent_count"]
                unconfirmed_count = counts["unconfirmed_count"]
                failed_count = counts["failed_count"]
                selected_count = max(selected_count, counts["total_count"])
                browser_closed = "has been closed" in run_error or "Target page" in run_error
                if sent_count and not failed_count and browser_closed:
                    # The comment(s) were already published; a browser window
                    # closed after that should not mark the whole run failed.
                    self._update_run(
                        run_id,
                        status="completed",
                        candidate_count=candidate_count,
                        selected_count=selected_count,
                        sent_count=sent_count,
                        unconfirmed_count=unconfirmed_count,
                        failed_count=0,
                        stopped_reason="浏览器已关闭，已完成的发送结果已保留",
                        last_error=None,
                        error_screenshot=None,
                        finished_at=now_beijing_iso(),
                        current_keyword=None,
                    )
                    self._set_task_status(
                        task_id,
                        "ready",
                        last_run_id=run_id,
                        error=None,
                        screenshot=None,
                    )
                    return {
                        "task": self.get_task(task_id),
                        "run": self.get_run(run_id),
                        "results": self.list_results(run_id),
                    }
                run_screenshot = await self._save_error_screenshot(page, f"run_{run_id}_failed")
                self._update_run(
                    run_id,
                    status="failed",
                    candidate_count=candidate_count,
                    selected_count=selected_count,
                    sent_count=sent_count,
                    unconfirmed_count=unconfirmed_count,
                    failed_count=max(1, failed_count),
                    stopped_reason="任务执行异常，已停止后续自动发送",
                    last_error=run_error,
                    error_screenshot=run_screenshot or None,
                    finished_at=now_beijing_iso(),
                    current_keyword=None,
                )
                self._set_task_status(
                    task_id,
                    "failed",
                    last_run_id=run_id,
                    error=run_error,
                    screenshot=run_screenshot or None,
                )
                raise
            finally:
                if context is not None:
                    try:
                        await context.close()
                    except Exception:
                        pass
                if browser is not None:
                    try:
                        await browser.close()
                    except Exception:
                        pass
                if playwright is not None:
                    try:
                        await playwright.stop()
                    except Exception:
                        pass

        return {
            "task": self.get_task(task_id),
            "run": self.get_run(run_id),
            "results": self.list_results(run_id),
        }


douyin_search_outreach_service = DouyinSearchOutreachService()
