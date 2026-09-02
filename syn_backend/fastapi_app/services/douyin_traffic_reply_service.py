from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import quote, unquote

from fastapi_app.core.config import settings
from fastapi_app.core.logger import logger
from fastapi_app.core.timezone_utils import now_beijing_iso
from fastapi_app.services.comment_image_service import (
    decode_comment_templates,
    normalize_comment_templates,
)
from fastapi_app.services.comment_ai_service import CommentAIService
from fastapi_app.services.douyin_comment_lifecycle_service import douyin_comment_lifecycle_service
from fastapi_app.services.ip_pool_service import get_ip_pool_service
from myUtils.cookie_manager import cookie_manager
from myUtils.playwright_context_factory import create_context_with_policy
from utils.playwright_provider import async_playwright


DB_PATH = Path(settings.DATABASE_PATH)
TRAFFIC_ERROR_DIR = Path(settings.DATA_DIR) / "logs" / "douyin_traffic_errors"
MAX_KEYWORDS = 20
MAX_COMMENT_TEMPLATES = 20
MAX_COMMENT_LENGTH = 300
MAX_VIDEOS_PER_KEYWORD = 30
MAX_DAILY_SEND_LIMIT = 50
MAX_TRAFFIC_COMMENTS_PER_VIDEO = 100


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


def normalize_search_video_candidates(candidates: Iterable[Dict[str, Any]], keyword: str) -> List[Dict[str, Any]]:
    """Normalize browser search cards and remove duplicate aweme IDs."""
    normalized: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        aweme_id = _extract_aweme_id(candidate.get("aweme_id") or candidate.get("video_id") or candidate.get("video_url") or candidate.get("url"))
        if not aweme_id or aweme_id in seen:
            continue
        seen.add(aweme_id)
        normalized.append(
            {
                "aweme_id": aweme_id,
                "video_url": f"https://www.douyin.com/video/{aweme_id}",
                "title": str(candidate.get("title") or candidate.get("desc") or "").strip()[:500],
                "author_name": str(candidate.get("author_name") or candidate.get("author") or "").strip()[:120],
                "author_id": str(candidate.get("author_id") or "").strip()[:160],
                "cover_url": str(candidate.get("cover_url") or candidate.get("thumbnail") or "").strip()[:2000],
                "stats": candidate.get("stats") if isinstance(candidate.get("stats"), dict) else {},
                "keyword": str(candidate.get("keyword") or keyword).strip()[:100],
                "raw_data": candidate,
            }
        )
    return normalized


class DouyinTrafficReplyService:
    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._locks: Dict[str, asyncio.Lock] = {}
        self.ensure_schema()
        self._comment_ai_service = CommentAIService(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @staticmethod
    def _ensure_column(
        conn: sqlite3.Connection,
        table_name: str,
        column_name: str,
        declaration: str,
    ) -> None:
        columns = {
            str(row[1])
            for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        }
        if column_name not in columns:
            conn.execute(
                f"ALTER TABLE {table_name} ADD COLUMN {column_name} {declaration}"
            )

    def ensure_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_traffic_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    keywords_json TEXT NOT NULL,
                    comment_templates_json TEXT NOT NULL,
                    max_videos_per_keyword INTEGER NOT NULL DEFAULT 10,
                    daily_send_limit INTEGER NOT NULL DEFAULT 5,
                    status TEXT NOT NULL DEFAULT 'draft',
                    last_error TEXT,
                    last_error_screenshot TEXT,
                    last_searched_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_traffic_videos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    keyword TEXT NOT NULL,
                    aweme_id TEXT NOT NULL,
                    video_url TEXT NOT NULL,
                    title TEXT,
                    author_name TEXT,
                    author_id TEXT,
                    cover_url TEXT,
                    stats_json TEXT NOT NULL DEFAULT '{}',
                    raw_data TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'discovered',
                    last_error TEXT,
                    discovered_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(task_id, aweme_id),
                    FOREIGN KEY(task_id) REFERENCES douyin_traffic_tasks(id) ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_traffic_reply_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    video_id INTEGER NOT NULL,
                    account_id TEXT NOT NULL,
                    comment_text TEXT NOT NULL,
                    image_paths_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'pending_review',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    cid TEXT,
                    outbound_record_id INTEGER,
                    last_error TEXT,
                    error_screenshot TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    sent_at TEXT,
                    UNIQUE(task_id, video_id),
                    FOREIGN KEY(task_id) REFERENCES douyin_traffic_tasks(id) ON DELETE CASCADE,
                    FOREIGN KEY(video_id) REFERENCES douyin_traffic_videos(id) ON DELETE CASCADE
                )
                """
            )
            self._ensure_column(
                conn,
                "douyin_traffic_reply_jobs",
                "image_paths_json",
                "TEXT NOT NULL DEFAULT '[]'",
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_traffic_audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    video_id INTEGER,
                    job_id INTEGER,
                    event_type TEXT NOT NULL,
                    details_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_traffic_comments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    video_id INTEGER NOT NULL,
                    aweme_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    parent_comment_id TEXT,
                    comment_level INTEGER NOT NULL DEFAULT 1,
                    is_author_comment INTEGER NOT NULL DEFAULT 0,
                    commenter_id TEXT,
                    commenter_name TEXT,
                    comment_text TEXT NOT NULL,
                    like_count INTEGER NOT NULL DEFAULT 0,
                    comment_time TEXT,
                    matched_keywords_json TEXT NOT NULL DEFAULT '[]',
                    filter_status TEXT NOT NULL DEFAULT 'unmatched',
                    ai_status TEXT NOT NULL DEFAULT 'not_analyzed',
                    ai_decision TEXT,
                    ai_confidence REAL,
                    ai_reply TEXT,
                    ai_reason TEXT,
                    raw_data TEXT NOT NULL DEFAULT '{}',
                    last_error TEXT,
                    collected_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(task_id, video_id, comment_id),
                    FOREIGN KEY(task_id) REFERENCES douyin_traffic_tasks(id) ON DELETE CASCADE,
                    FOREIGN KEY(video_id) REFERENCES douyin_traffic_videos(id) ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_traffic_comment_reply_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    comment_db_id INTEGER NOT NULL,
                    account_id TEXT NOT NULL,
                    aweme_id TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    reply_text TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    error_screenshot TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    sent_at TEXT,
                    UNIQUE(comment_db_id),
                    UNIQUE(account_id, aweme_id, comment_id),
                    FOREIGN KEY(task_id) REFERENCES douyin_traffic_tasks(id) ON DELETE CASCADE,
                    FOREIGN KEY(comment_db_id) REFERENCES douyin_traffic_comments(id) ON DELETE CASCADE
                )
                """
            )
            # Packaged versions can reopen an older database. Keep collected
            # comments and add only the fields needed by the AI review flow.
            for column_name, declaration in (
                ("ai_intent", "TEXT"),
                ("ai_risk_flags_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("ai_facts_used_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("ai_model_name", "TEXT"),
                ("ai_analyzed_at", "TEXT"),
                ("ai_error", "TEXT"),
            ):
                self._ensure_column(
                    conn,
                    "douyin_traffic_comments",
                    column_name,
                    declaration,
                )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_douyin_traffic_videos_task ON douyin_traffic_videos(task_id, status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_douyin_traffic_jobs_task ON douyin_traffic_reply_jobs(task_id, status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_douyin_traffic_jobs_account ON douyin_traffic_reply_jobs(account_id, status, updated_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_douyin_traffic_comments_task ON douyin_traffic_comments(task_id, filter_status, updated_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_douyin_traffic_comments_video ON douyin_traffic_comments(video_id, comment_level)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_douyin_traffic_comment_jobs_task ON douyin_traffic_comment_reply_jobs(task_id, status, updated_at)")
            conn.commit()

    @staticmethod
    def _normalize_keywords(keywords: Iterable[Any]) -> List[str]:
        result: List[str] = []
        seen: set[str] = set()
        for value in keywords:
            item = str(value or "").strip()
            if not item or item in seen:
                continue
            if len(item) > 50:
                raise ValueError("单个关键词不能超过50个字符")
            seen.add(item)
            result.append(item)
        if not result:
            raise ValueError("至少需要一个搜索关键词")
        if len(result) > MAX_KEYWORDS:
            raise ValueError(f"关键词最多支持{MAX_KEYWORDS}个")
        return result

    @staticmethod
    def _normalize_templates(templates: Iterable[Any]) -> List[Dict[str, Any]]:
        return normalize_comment_templates(
            templates,
            max_templates=MAX_COMMENT_TEMPLATES,
            max_text_length=MAX_COMMENT_LENGTH,
        )

    def _lock(self, key: str) -> asyncio.Lock:
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    def _account(self, account_id: str) -> Dict[str, Any]:
        account = cookie_manager.get_account_by_id(str(account_id).strip())
        if not account:
            raise ValueError("抖音账号不存在")
        if str(account.get("platform") or "").strip().lower() != "douyin":
            raise ValueError("引流任务只能使用抖音账号")
        cookie_file = account.get("cookie_file") or account.get("cookieFile")
        storage_state = account.get("cookie") or cookie_manager._read_cookie_file(cookie_file or "")
        if not storage_state:
            raise ValueError("抖音账号缺少有效登录状态，请重新登录")
        return dict(account)

    def create_task(
        self,
        *,
        name: str,
        account_id: str,
        keywords: Iterable[Any],
        comment_templates: Iterable[Any],
        max_videos_per_keyword: int = 10,
        daily_send_limit: int = 5,
    ) -> Dict[str, Any]:
        name = str(name or "").strip()
        if not name:
            raise ValueError("任务名称不能为空")
        keywords_list = self._normalize_keywords(keywords)
        templates_list = self._normalize_templates(comment_templates)
        self._account(account_id)
        max_videos = max(1, min(int(max_videos_per_keyword), MAX_VIDEOS_PER_KEYWORD))
        daily_limit = max(1, min(int(daily_send_limit), MAX_DAILY_SEND_LIMIT))
        now = now_beijing_iso()
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                """
                INSERT INTO douyin_traffic_tasks (
                    name, account_id, keywords_json, comment_templates_json,
                    max_videos_per_keyword, daily_send_limit, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'draft', ?, ?)
                """,
                (
                    name,
                    str(account_id).strip(),
                    json.dumps(keywords_list, ensure_ascii=False),
                    json.dumps(templates_list, ensure_ascii=False),
                    max_videos,
                    daily_limit,
                    now,
                    now,
                ),
            )
            conn.commit()
            task_id = int(cursor.lastrowid)
        self._audit(task_id, "task_created", {"keyword_count": len(keywords_list)})
        return self.get_task(task_id)

    def update_task(self, task_id: int, **updates: Any) -> Dict[str, Any]:
        task = self.get_task(task_id)
        values: Dict[str, Any] = {}
        if "name" in updates and updates["name"] is not None:
            name = str(updates["name"]).strip()
            if not name:
                raise ValueError("任务名称不能为空")
            values["name"] = name
        if "account_id" in updates and updates["account_id"] is not None:
            self._account(str(updates["account_id"]))
            values["account_id"] = str(updates["account_id"]).strip()
        if "keywords" in updates and updates["keywords"] is not None:
            values["keywords_json"] = json.dumps(self._normalize_keywords(updates["keywords"]), ensure_ascii=False)
        if "comment_templates" in updates and updates["comment_templates"] is not None:
            values["comment_templates_json"] = json.dumps(self._normalize_templates(updates["comment_templates"]), ensure_ascii=False)
        if "max_videos_per_keyword" in updates and updates["max_videos_per_keyword"] is not None:
            values["max_videos_per_keyword"] = max(1, min(int(updates["max_videos_per_keyword"]), MAX_VIDEOS_PER_KEYWORD))
        if "daily_send_limit" in updates and updates["daily_send_limit"] is not None:
            values["daily_send_limit"] = max(1, min(int(updates["daily_send_limit"]), MAX_DAILY_SEND_LIMIT))
        if not values:
            return task
        values["updated_at"] = now_beijing_iso()
        assignments = ", ".join(f"{key} = ?" for key in values)
        with closing(self._connect()) as conn:
            conn.execute(f"UPDATE douyin_traffic_tasks SET {assignments} WHERE id = ?", (*values.values(), task_id))
            conn.commit()
        return self.get_task(task_id)

    def delete_task(self, task_id: int) -> None:
        self.get_task(task_id)
        with closing(self._connect()) as conn:
            conn.execute("DELETE FROM douyin_traffic_tasks WHERE id = ?", (task_id,))
            conn.commit()

    def _decode_task(self, row: sqlite3.Row) -> Dict[str, Any]:
        task = dict(row)
        task["keywords"] = _json_list(task.pop("keywords_json", []))
        template_items = decode_comment_templates(task.pop("comment_templates_json", []))
        task["comment_template_items"] = template_items
        task["comment_templates"] = [item["text"] for item in template_items]
        with closing(self._connect()) as conn:
            counts = conn.execute(
                """
                SELECT
                    COUNT(v.id) AS video_count,
                    SUM(CASE WHEN v.status = 'discovered' THEN 1 ELSE 0 END) AS discovered_count,
                    SUM(CASE WHEN v.status = 'queued' THEN 1 ELSE 0 END) AS queued_video_count,
                    SUM(CASE WHEN v.status = 'commented' THEN 1 ELSE 0 END) AS commented_count
                FROM douyin_traffic_videos v WHERE v.task_id = ?
                """,
                (int(task["id"]),),
            ).fetchone()
            comments = conn.execute(
                """
                SELECT
                    COUNT(*) AS comment_count,
                    SUM(CASE WHEN filter_status = 'matched' THEN 1 ELSE 0 END) AS matched_comment_count,
                    SUM(CASE WHEN ai_status IN ('approved', 'manual_review', 'queued', 'sent') THEN 1 ELSE 0 END) AS ai_processed_comment_count
                FROM douyin_traffic_comments WHERE task_id = ?
                """,
                (int(task["id"]),),
            ).fetchone()
            jobs = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN status = 'pending_review' THEN 1 ELSE 0 END) AS pending_review_count,
                    SUM(CASE WHEN status = 'sending' THEN 1 ELSE 0 END) AS sending_count,
                    SUM(CASE WHEN status = 'sent' THEN 1 ELSE 0 END) AS sent_count,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_count
                FROM douyin_traffic_reply_jobs WHERE task_id = ?
                """,
                (int(task["id"]),),
            ).fetchone()
        for key in ("video_count", "discovered_count", "queued_video_count", "commented_count"):
            task[key] = int((counts[key] if counts else 0) or 0)
        for key in ("pending_review_count", "sending_count", "sent_count", "failed_count"):
            task[key] = int((jobs[key] if jobs else 0) or 0)
        for key in ("comment_count", "matched_comment_count", "ai_processed_comment_count"):
            task[key] = int((comments[key] if comments else 0) or 0)
        return task

    def list_tasks(self, *, account_id: Optional[str] = None, limit: int = 100) -> Dict[str, Any]:
        clauses: List[str] = []
        params: List[Any] = []
        if account_id:
            clauses.append("account_id = ?")
            params.append(str(account_id))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        bound = max(1, min(int(limit), 500))
        with closing(self._connect()) as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM douyin_traffic_tasks {where}", params).fetchone()[0] or 0)
            rows = conn.execute(
                f"SELECT * FROM douyin_traffic_tasks {where} ORDER BY id DESC LIMIT ?",
                (*params, bound),
            ).fetchall()
        return {"total": total, "items": [self._decode_task(row) for row in rows]}

    def get_task(self, task_id: int) -> Dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM douyin_traffic_tasks WHERE id = ?", (int(task_id),)).fetchone()
        if not row:
            raise ValueError("引流任务不存在")
        return self._decode_task(row)

    def list_videos(self, task_id: int, *, limit: int = 500) -> Dict[str, Any]:
        self.get_task(task_id)
        bound = max(1, min(int(limit), 1000))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM douyin_traffic_videos WHERE task_id = ? ORDER BY id DESC LIMIT ?",
                (int(task_id), bound),
            ).fetchall()
        return {"total": len(rows), "items": [self._decode_video(row) for row in rows]}

    def list_jobs(self, task_id: int, *, limit: int = 500) -> Dict[str, Any]:
        self.get_task(task_id)
        bound = max(1, min(int(limit), 1000))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT j.*, v.aweme_id, v.video_url, v.title, v.author_name, v.cover_url, v.status AS video_status
                FROM douyin_traffic_reply_jobs j
                JOIN douyin_traffic_videos v ON v.id = j.video_id
                WHERE j.task_id = ? ORDER BY j.id DESC LIMIT ?
                """,
                (int(task_id), bound),
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["image_paths"] = _json_list(item.pop("image_paths_json", []))
            items.append(item)
        return {"total": len(items), "items": items}

    @staticmethod
    def _matched_keywords(text: str, keywords: Iterable[Any]) -> List[str]:
        normalized_text = str(text or "").strip().casefold()
        if not normalized_text:
            return []
        return list(
            dict.fromkeys(
                str(keyword).strip()
                for keyword in keywords
                if str(keyword or "").strip() and str(keyword).strip().casefold() in normalized_text
            )
        )

    @staticmethod
    def _comment_id(comment: Dict[str, Any]) -> str:
        return str(comment.get("cid") or comment.get("comment_id") or comment.get("id") or "").strip()

    @staticmethod
    def _comment_user(comment: Dict[str, Any]) -> Dict[str, Any]:
        user = comment.get("user")
        return dict(user) if isinstance(user, dict) else {}

    @staticmethod
    def _author_key(value: Any) -> str:
        text = unquote(str(value or "")).strip().rstrip("/")
        if not text:
            return ""
        return text.rsplit("/", 1)[-1].lstrip("@").strip().casefold()

    def _is_target_author_comment(self, video: Dict[str, Any], comment: Dict[str, Any]) -> bool:
        user = self._comment_user(comment)
        known_names = {
            str(video.get("author_name") or "").strip().casefold(),
            self._author_key(video.get("author_id")),
        }
        known_names.discard("")
        comment_values = {
            str(user.get(key) or "").strip().casefold()
            for key in ("nickname", "unique_id", "uid", "sec_uid")
            if str(user.get(key) or "").strip()
        }
        comment_values.update(
            self._author_key(user.get(key))
            for key in ("nickname", "unique_id", "uid", "sec_uid")
            if self._author_key(user.get(key))
        )
        return bool(known_names.intersection(comment_values))

    def _normalize_traffic_comment(
        self,
        task: Dict[str, Any],
        video: Dict[str, Any],
        comment: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        comment_id = self._comment_id(comment)
        text = str(comment.get("text") or comment.get("content") or "").strip()
        if not comment_id or not text:
            return None
        parent_id = str(comment.get("reply_id") or comment.get("parent_id") or "").strip()
        if parent_id == "0":
            parent_id = ""
        try:
            level = int(comment.get("level") or (2 if parent_id else 1))
        except (TypeError, ValueError):
            level = 2 if parent_id else 1
        user = self._comment_user(comment)
        is_author = bool(comment.get("label_type") == 1 or str(comment.get("label_text") or "").strip() == "作者")
        is_author = is_author or self._is_target_author_comment(video, comment)
        if level != 1 or is_author:
            filter_status = "excluded"
        else:
            filter_status = "matched" if self._matched_keywords(text, task["keywords"]) else "unmatched"
        return {
            "task_id": int(task["id"]),
            "video_id": int(video["id"]),
            "aweme_id": str(video["aweme_id"]),
            "account_id": str(task["account_id"]),
            "comment_id": comment_id,
            "parent_comment_id": parent_id or None,
            "comment_level": level,
            "is_author_comment": 1 if is_author else 0,
            "commenter_id": str(user.get("uid") or user.get("sec_uid") or "").strip() or None,
            "commenter_name": str(user.get("nickname") or user.get("unique_id") or "").strip() or None,
            "comment_text": text[:1000],
            "like_count": self._safe_int(comment.get("digg_count") or comment.get("like_count")),
            "comment_time": self._format_comment_time(comment.get("create_time")),
            "matched_keywords": self._matched_keywords(text, task["keywords"]),
            "filter_status": filter_status,
            "raw_data": comment,
        }

    @staticmethod
    def _safe_int(value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _format_comment_time(value: Any) -> str:
        if value is None or value == "":
            return ""
        try:
            timestamp = int(value)
            if timestamp > 100000000000:
                timestamp //= 1000
            return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
        except (TypeError, ValueError, OSError):
            return str(value)

    def _upsert_traffic_comment(self, comment: Dict[str, Any]) -> Dict[str, Any]:
        now = now_beijing_iso()
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO douyin_traffic_comments (
                    task_id, video_id, aweme_id, account_id, comment_id, parent_comment_id,
                    comment_level, is_author_comment, commenter_id, commenter_name, comment_text,
                    like_count, comment_time, matched_keywords_json, filter_status, raw_data,
                    collected_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id, video_id, comment_id) DO UPDATE SET
                    parent_comment_id = excluded.parent_comment_id,
                    comment_level = excluded.comment_level,
                    is_author_comment = excluded.is_author_comment,
                    commenter_id = excluded.commenter_id,
                    commenter_name = excluded.commenter_name,
                    comment_text = excluded.comment_text,
                    like_count = excluded.like_count,
                    comment_time = excluded.comment_time,
                    matched_keywords_json = excluded.matched_keywords_json,
                    filter_status = excluded.filter_status,
                    raw_data = excluded.raw_data,
                    ai_status = CASE
                        WHEN douyin_traffic_comments.comment_text <> excluded.comment_text
                            OR douyin_traffic_comments.comment_level <> excluded.comment_level
                            OR douyin_traffic_comments.is_author_comment <> excluded.is_author_comment
                            OR douyin_traffic_comments.filter_status <> excluded.filter_status
                        THEN 'not_analyzed'
                        ELSE douyin_traffic_comments.ai_status
                    END,
                    ai_intent = CASE
                        WHEN douyin_traffic_comments.comment_text <> excluded.comment_text
                            OR douyin_traffic_comments.comment_level <> excluded.comment_level
                            OR douyin_traffic_comments.is_author_comment <> excluded.is_author_comment
                            OR douyin_traffic_comments.filter_status <> excluded.filter_status
                        THEN NULL
                        ELSE douyin_traffic_comments.ai_intent
                    END,
                    ai_decision = CASE
                        WHEN douyin_traffic_comments.comment_text <> excluded.comment_text
                            OR douyin_traffic_comments.comment_level <> excluded.comment_level
                            OR douyin_traffic_comments.is_author_comment <> excluded.is_author_comment
                            OR douyin_traffic_comments.filter_status <> excluded.filter_status
                        THEN NULL
                        ELSE douyin_traffic_comments.ai_decision
                    END,
                    ai_confidence = CASE
                        WHEN douyin_traffic_comments.comment_text <> excluded.comment_text
                            OR douyin_traffic_comments.comment_level <> excluded.comment_level
                            OR douyin_traffic_comments.is_author_comment <> excluded.is_author_comment
                            OR douyin_traffic_comments.filter_status <> excluded.filter_status
                        THEN NULL
                        ELSE douyin_traffic_comments.ai_confidence
                    END,
                    ai_reply = CASE
                        WHEN douyin_traffic_comments.comment_text <> excluded.comment_text
                            OR douyin_traffic_comments.comment_level <> excluded.comment_level
                            OR douyin_traffic_comments.is_author_comment <> excluded.is_author_comment
                            OR douyin_traffic_comments.filter_status <> excluded.filter_status
                        THEN NULL
                        ELSE douyin_traffic_comments.ai_reply
                    END,
                    ai_risk_flags_json = CASE
                        WHEN douyin_traffic_comments.comment_text <> excluded.comment_text
                            OR douyin_traffic_comments.comment_level <> excluded.comment_level
                            OR douyin_traffic_comments.is_author_comment <> excluded.is_author_comment
                            OR douyin_traffic_comments.filter_status <> excluded.filter_status
                        THEN '[]'
                        ELSE douyin_traffic_comments.ai_risk_flags_json
                    END,
                    ai_facts_used_json = CASE
                        WHEN douyin_traffic_comments.comment_text <> excluded.comment_text
                            OR douyin_traffic_comments.comment_level <> excluded.comment_level
                            OR douyin_traffic_comments.is_author_comment <> excluded.is_author_comment
                            OR douyin_traffic_comments.filter_status <> excluded.filter_status
                        THEN '[]'
                        ELSE douyin_traffic_comments.ai_facts_used_json
                    END,
                    ai_reason = CASE
                        WHEN douyin_traffic_comments.comment_text <> excluded.comment_text
                            OR douyin_traffic_comments.comment_level <> excluded.comment_level
                            OR douyin_traffic_comments.is_author_comment <> excluded.is_author_comment
                            OR douyin_traffic_comments.filter_status <> excluded.filter_status
                        THEN NULL
                        ELSE douyin_traffic_comments.ai_reason
                    END,
                    ai_model_name = CASE
                        WHEN douyin_traffic_comments.comment_text <> excluded.comment_text
                            OR douyin_traffic_comments.comment_level <> excluded.comment_level
                            OR douyin_traffic_comments.is_author_comment <> excluded.is_author_comment
                            OR douyin_traffic_comments.filter_status <> excluded.filter_status
                        THEN NULL
                        ELSE douyin_traffic_comments.ai_model_name
                    END,
                    ai_analyzed_at = CASE
                        WHEN douyin_traffic_comments.comment_text <> excluded.comment_text
                            OR douyin_traffic_comments.comment_level <> excluded.comment_level
                            OR douyin_traffic_comments.is_author_comment <> excluded.is_author_comment
                            OR douyin_traffic_comments.filter_status <> excluded.filter_status
                        THEN NULL
                        ELSE douyin_traffic_comments.ai_analyzed_at
                    END,
                    ai_error = CASE
                        WHEN douyin_traffic_comments.comment_text <> excluded.comment_text
                            OR douyin_traffic_comments.comment_level <> excluded.comment_level
                            OR douyin_traffic_comments.is_author_comment <> excluded.is_author_comment
                            OR douyin_traffic_comments.filter_status <> excluded.filter_status
                        THEN NULL
                        ELSE douyin_traffic_comments.ai_error
                    END,
                    updated_at = excluded.updated_at
                """,
                (
                    comment["task_id"],
                    comment["video_id"],
                    comment["aweme_id"],
                    comment["account_id"],
                    comment["comment_id"],
                    comment.get("parent_comment_id"),
                    comment["comment_level"],
                    comment["is_author_comment"],
                    comment.get("commenter_id"),
                    comment.get("commenter_name"),
                    comment["comment_text"],
                    comment["like_count"],
                    comment.get("comment_time"),
                    json.dumps(comment.get("matched_keywords") or [], ensure_ascii=False),
                    comment["filter_status"],
                    json.dumps(comment.get("raw_data") or {}, ensure_ascii=False, default=str),
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM douyin_traffic_comments WHERE task_id = ? AND video_id = ? AND comment_id = ?",
                (comment["task_id"], comment["video_id"], comment["comment_id"]),
            ).fetchone()
            conn.commit()
        return self._decode_traffic_comment(dict(row))

    @staticmethod
    def _decode_traffic_comment(row: Dict[str, Any]) -> Dict[str, Any]:
        item = dict(row)
        for key in ("matched_keywords_json", "raw_data", "ai_risk_flags_json", "ai_facts_used_json"):
            if key not in item:
                continue
            raw = item.pop(key)
            output_key = key.replace("_json", "")
            try:
                item[output_key] = json.loads(raw) if isinstance(raw, str) else raw
            except json.JSONDecodeError:
                    item[output_key] = [] if key != "raw_data" else {}
        return item

    def _update_traffic_comment_ai(
        self,
        comment_id: int,
        *,
        ai_status: str,
        payload: Dict[str, Any],
        error: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = now_beijing_iso()
        risk_flags = [
            str(item).strip()
            for item in payload.get("risk_flags") or []
            if str(item).strip()
        ]
        facts_used = [
            str(item).strip()
            for item in payload.get("facts_used") or []
            if str(item).strip()
        ]
        with closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE douyin_traffic_comments
                SET ai_status = ?, ai_intent = ?, ai_decision = ?, ai_confidence = ?,
                    ai_reply = ?, ai_risk_flags_json = ?, ai_facts_used_json = ?,
                    ai_reason = ?, ai_model_name = ?, ai_analyzed_at = ?, ai_error = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    str(ai_status),
                    str(payload.get("intent") or "").strip() or None,
                    str(payload.get("decision") or "").strip() or None,
                    self._safe_float(payload.get("confidence")),
                    str(payload.get("reply") or "").strip() or None,
                    json.dumps(list(dict.fromkeys(risk_flags)), ensure_ascii=False),
                    json.dumps(list(dict.fromkeys(facts_used)), ensure_ascii=False),
                    str(payload.get("reason") or "").strip() or None,
                    str(payload.get("model_name") or "").strip() or None,
                    now,
                    str(error or "").strip() or None,
                    now,
                    int(comment_id),
                ),
            )
            row = conn.execute(
                "SELECT * FROM douyin_traffic_comments WHERE id = ?",
                (int(comment_id),),
            ).fetchone()
            conn.commit()
        if not row:
            raise ValueError("引流评论不存在")
        return self._decode_traffic_comment(dict(row))

    @staticmethod
    def _safe_float(value: Any) -> Optional[float]:
        try:
            return max(0.0, min(float(value), 1.0))
        except (TypeError, ValueError):
            return None

    def _traffic_comment_context(self, task: Dict[str, Any], comment: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "keywords": task.get("keywords") or [],
            "comment_templates": task.get("comment_templates") or [],
            "task_name": task.get("name") or "",
            "account_id": task.get("account_id") or "",
            "video": {
                "aweme_id": comment.get("aweme_id") or "",
                "title": comment.get("title") or "",
                "author_name": comment.get("author_name") or "",
                "video_url": comment.get("video_url") or "",
            },
        }

    async def analyze_comments(
        self,
        task_id: int,
        *,
        comment_ids: Optional[Iterable[Any]] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Analyze selected first-level comments and persist reviewable drafts."""
        async with self._lock(f"task-comments-ai:{int(task_id)}"):
            task = self.get_task(task_id)
            selected_ids: List[int] = []
            for value in comment_ids or []:
                try:
                    item_id = int(value)
                except (TypeError, ValueError):
                    continue
                if item_id not in selected_ids:
                    selected_ids.append(item_id)
            if not selected_ids:
                raise ValueError("至少选择一条评论进行 AI 分析")

            placeholders = ", ".join("?" for _ in selected_ids)
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    f"""
                    SELECT c.*, v.aweme_id AS video_aweme_id, v.video_url,
                           v.title, v.author_name, v.cover_url
                    FROM douyin_traffic_comments c
                    JOIN douyin_traffic_videos v ON v.id = c.video_id
                    WHERE c.task_id = ? AND c.id IN ({placeholders})
                    ORDER BY c.id ASC
                    """,
                    (int(task_id), *selected_ids),
                ).fetchall()
            if len(rows) != len(selected_ids):
                raise ValueError("部分评论不属于当前任务")

            analyzed: List[Dict[str, Any]] = []
            errors: List[Dict[str, Any]] = []
            for row in rows:
                comment = self._decode_traffic_comment(dict(row))
                if not force and str(comment.get("ai_status") or "") in {
                    "approved",
                    "manual_review",
                    "ignored",
                    "queued",
                    "sent",
                }:
                    analyzed.append(comment)
                    continue
                if int(comment.get("comment_level") or 1) != 1:
                    payload = {
                        "decision": "ignore",
                        "intent": "secondary_comment",
                        "confidence": 1.0,
                        "reply": "",
                        "risk_flags": ["secondary_comment"],
                        "facts_used": [],
                        "reason": "仅处理一级评论",
                        "model_name": None,
                    }
                    analyzed.append(
                        self._update_traffic_comment_ai(
                            int(comment["id"]),
                            ai_status="ignored",
                            payload=payload,
                        )
                    )
                    continue
                if int(comment.get("is_author_comment") or 0):
                    payload = {
                        "decision": "ignore",
                        "intent": "author_comment",
                        "confidence": 1.0,
                        "reply": "",
                        "risk_flags": ["author_comment"],
                        "facts_used": [],
                        "reason": "作者评论不进入引流回复候选",
                        "model_name": None,
                    }
                    analyzed.append(
                        self._update_traffic_comment_ai(
                            int(comment["id"]),
                            ai_status="ignored",
                            payload=payload,
                        )
                    )
                    continue
                try:
                    payload = await self._comment_ai_service.analyze_traffic_comment(
                        comment,
                        self._traffic_comment_context(task, comment),
                    )
                    status = {
                        "auto_reply": "approved",
                        "manual_review": "manual_review",
                        "ignore": "ignored",
                    }.get(str(payload.get("decision") or "manual_review"), "manual_review")
                    analyzed.append(
                        self._update_traffic_comment_ai(
                            int(comment["id"]),
                            ai_status=status,
                            payload=payload,
                        )
                    )
                    self._audit(
                        task_id,
                        "traffic_comment_analyzed",
                        {
                            "comment_id": int(comment["id"]),
                            "ai_status": status,
                            "decision": payload.get("decision"),
                            "confidence": payload.get("confidence"),
                        },
                        video_id=int(comment["video_id"]),
                    )
                except Exception as exc:  # noqa: BLE001
                    payload = {
                        "decision": "manual_review",
                        "intent": "analysis_failed",
                        "confidence": 0.0,
                        "reply": "",
                        "risk_flags": ["analysis_failed"],
                        "facts_used": [],
                        "reason": "AI 分析失败，已转人工处理",
                        "model_name": None,
                    }
                    updated = self._update_traffic_comment_ai(
                        int(comment["id"]),
                        ai_status="failed",
                        payload=payload,
                        error=str(exc),
                    )
                    analyzed.append(updated)
                    errors.append({"comment_id": int(comment["id"]), "error": str(exc)[:2000]})
                    self._audit(
                        task_id,
                        "traffic_comment_analysis_failed",
                        {"comment_id": int(comment["id"]), "error": str(exc)[:2000]},
                        video_id=int(comment["video_id"]),
                    )

            return {
                "task": self.get_task(task_id),
                "requested_count": len(selected_ids),
                "analyzed_count": len(analyzed),
                "failed_count": len(errors),
                "errors": errors,
                "comments": {"total": len(analyzed), "items": analyzed},
            }

    def update_comment_draft(
        self,
        task_id: int,
        comment_id: int,
        reply_text: str,
    ) -> Dict[str, Any]:
        """Persist an edited draft and move it into explicit manual review."""
        self.get_task(task_id)
        normalized_reply = str(reply_text or "").strip()
        if not normalized_reply:
            raise ValueError("回复草稿不能为空")
        if len(normalized_reply) > MAX_COMMENT_LENGTH:
            raise ValueError(f"回复草稿不能超过{MAX_COMMENT_LENGTH}个字符")

        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT c.id, c.video_id, c.comment_level, c.is_author_comment
                FROM douyin_traffic_comments c
                WHERE c.task_id = ? AND c.id = ?
                """,
                (int(task_id), int(comment_id)),
            ).fetchone()
            if not row:
                raise ValueError("引流评论不存在")
            if int(row["comment_level"] or 1) != 1:
                raise ValueError("仅支持编辑一级评论回复草稿")
            if int(row["is_author_comment"] or 0):
                raise ValueError("作者评论不能编辑回复草稿")
            now = now_beijing_iso()
            conn.execute(
                """
                UPDATE douyin_traffic_comments
                SET ai_status = 'manual_review', ai_decision = 'manual_review',
                    ai_reply = ?, ai_error = NULL, updated_at = ?
                WHERE task_id = ? AND id = ?
                """,
                (normalized_reply, now, int(task_id), int(comment_id)),
            )
            result = conn.execute(
                """
                SELECT c.*, v.aweme_id AS video_aweme_id, v.video_url,
                       v.title, v.author_name, v.cover_url
                FROM douyin_traffic_comments c
                JOIN douyin_traffic_videos v ON v.id = c.video_id
                WHERE c.task_id = ? AND c.id = ?
                """,
                (int(task_id), int(comment_id)),
            ).fetchone()
            conn.commit()
        self._audit(
            int(task_id),
            "traffic_comment_draft_updated",
            {"comment_id": int(comment_id), "reply_length": len(normalized_reply)},
            video_id=int(row["video_id"]),
        )
        return self._decode_traffic_comment(dict(result))

    def _traffic_comment_reply_job(self, job_id: int) -> Dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT j.*, t.daily_send_limit, c.video_id AS traffic_video_id, c.comment_text, c.commenter_name, c.ai_status,
                       c.ai_reason, c.ai_risk_flags_json, v.title, v.video_url,
                       v.author_name
                FROM douyin_traffic_comment_reply_jobs j
                JOIN douyin_traffic_tasks t ON t.id = j.task_id
                JOIN douyin_traffic_comments c ON c.id = j.comment_db_id
                JOIN douyin_traffic_videos v ON v.id = c.video_id
                WHERE j.id = ?
                """,
                (int(job_id),),
            ).fetchone()
        if not row:
            raise ValueError("引流评论回复任务不存在")
        item = dict(row)
        try:
            item["ai_risk_flags"] = json.loads(item.pop("ai_risk_flags_json") or "[]")
        except json.JSONDecodeError:
            item["ai_risk_flags"] = []
        return item

    def list_comment_reply_jobs(self, task_id: int, *, limit: int = 500) -> Dict[str, Any]:
        self.get_task(task_id)
        bound = max(1, min(int(limit), 1000))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT j.*, t.daily_send_limit, c.video_id AS traffic_video_id, c.comment_text, c.commenter_name, c.ai_status,
                       c.ai_reason, c.ai_risk_flags_json, v.title, v.video_url,
                       v.author_name
                FROM douyin_traffic_comment_reply_jobs j
                JOIN douyin_traffic_tasks t ON t.id = j.task_id
                JOIN douyin_traffic_comments c ON c.id = j.comment_db_id
                JOIN douyin_traffic_videos v ON v.id = c.video_id
                WHERE j.task_id = ?
                ORDER BY j.id DESC LIMIT ?
                """,
                (int(task_id), bound),
            ).fetchall()
        items: List[Dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["ai_risk_flags"] = json.loads(item.pop("ai_risk_flags_json") or "[]")
            except json.JSONDecodeError:
                item["ai_risk_flags"] = []
            items.append(item)
        return {"total": len(items), "items": items}

    def queue_comment_reply(
        self,
        task_id: int,
        comment_id: int,
        reply_text: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Manually approve a draft and add one external-comment reply job."""
        task = self.get_task(task_id)
        text = str(reply_text or "").strip()
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT c.*, v.aweme_id, v.video_url, v.title, v.author_name
                FROM douyin_traffic_comments c
                JOIN douyin_traffic_videos v ON v.id = c.video_id
                WHERE c.task_id = ? AND c.id = ?
                """,
                (int(task_id), int(comment_id)),
            ).fetchone()
            if not row:
                raise ValueError("引流评论不存在")
            comment = self._decode_traffic_comment(dict(row))
            if int(comment.get("comment_level") or 1) != 1:
                raise ValueError("仅支持回复一级评论")
            if int(comment.get("is_author_comment") or 0):
                raise ValueError("作者评论不能进入回复队列")
            if str(comment.get("ai_status") or "").strip() not in {"approved", "manual_review"}:
                raise ValueError("评论尚未通过 AI 分析或人工审核")
            text = text or str(comment.get("ai_reply") or "").strip()
            if not text:
                raise ValueError("回复草稿不能为空")
            if len(text) > MAX_COMMENT_LENGTH:
                raise ValueError(f"回复草稿不能超过{MAX_COMMENT_LENGTH}个字符")

            existing = conn.execute(
                """
                SELECT id, status
                FROM douyin_traffic_comment_reply_jobs
                WHERE comment_db_id = ?
                """,
                (int(comment_id),),
            ).fetchone()
            existing_external = conn.execute(
                """
                SELECT id, task_id, status
                FROM douyin_traffic_comment_reply_jobs
                WHERE account_id = ? AND aweme_id = ? AND comment_id = ? AND comment_db_id <> ?
                ORDER BY id DESC LIMIT 1
                """,
                (
                    str(task["account_id"]),
                    str(comment["aweme_id"]),
                    str(comment["comment_id"]),
                    int(comment_id),
                ),
            ).fetchone()
            if existing_external:
                raise ValueError("该账号已在其他引流任务中处理过此评论，已阻止重复回复")
            if existing and str(existing["status"]) in {"sent", "sending"}:
                raise ValueError("该评论已经发送或正在发送，不能重复提交")

            now = now_beijing_iso()
            if existing:
                conn.execute(
                    """
                    UPDATE douyin_traffic_comment_reply_jobs
                    SET reply_text = ?, status = 'queued', last_error = NULL,
                        updated_at = ?, sent_at = NULL
                    WHERE id = ?
                    """,
                    (text, now, int(existing["id"])),
                )
                job_id = int(existing["id"])
                deduplicated = True
            else:
                cursor = conn.execute(
                    """
                    INSERT INTO douyin_traffic_comment_reply_jobs (
                        task_id, comment_db_id, account_id, aweme_id, comment_id,
                        reply_text, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                    """,
                    (
                        int(task_id),
                        int(comment_id),
                        str(task["account_id"]),
                        str(comment["aweme_id"]),
                        str(comment["comment_id"]),
                        text,
                        now,
                        now,
                    ),
                )
                job_id = int(cursor.lastrowid)
                deduplicated = False
            conn.execute(
                "UPDATE douyin_traffic_comments SET ai_status = 'queued', ai_reply = ?, ai_error = NULL, updated_at = ? WHERE id = ?",
                (text, now, int(comment_id)),
            )
            conn.commit()
        self._audit(
            int(task_id),
            "traffic_comment_reply_queued",
            {"comment_id": int(comment_id), "job_id": job_id, "reply_length": len(text)},
            video_id=int(comment["video_id"]),
            job_id=job_id,
        )
        return {"job": self._traffic_comment_reply_job(job_id), "deduplicated": deduplicated}

    def _resolve_traffic_network(
        self,
        account_id: str,
        *,
        target_host: Optional[str] = None,
    ) -> Dict[str, Any]:
        ip_pool_service = get_ip_pool_service()
        bound_ip = ip_pool_service.get_ip_for_account(str(account_id or "").strip())
        if not bound_ip:
            return {
                "mode": "unbound_default",
                "ip_id": "",
                "proxy": None,
                "description": "账号未绑定代理，使用本机直连",
            }
        protocol = str(getattr(bound_ip.protocol, "value", bound_ip.protocol)).strip().lower()
        if protocol == "direct":
            return {
                "mode": "bound_direct",
                "ip_id": str(getattr(bound_ip, "id", "") or ""),
                "proxy": None,
                "description": "账号已明确绑定本机直连",
            }
        status = str(getattr(bound_ip.status, "value", bound_ip.status)).strip().lower()
        if status not in {"available", "in_use"}:
            raise RuntimeError(f"账号绑定代理状态为 {status}，已停止抖音引流操作")
        if target_host:
            proxy = ip_pool_service.get_playwright_proxy_config(
                bound_ip,
                target_host=target_host,
                target_port=443,
            )
        else:
            proxy = ip_pool_service.get_playwright_proxy_config(bound_ip)
        if not isinstance(proxy, dict) or not str(proxy.get("server") or "").strip():
            raise RuntimeError("账号绑定代理配置不完整，已停止抖音引流操作")
        return {
            "mode": "bound_proxy",
            "ip_id": str(getattr(bound_ip, "id", "") or ""),
            "proxy": {
                "server": str(proxy.get("server") or "").strip(),
                **({"username": str(proxy.get("username") or "")} if proxy.get("username") else {}),
                **({"password": str(proxy.get("password") or "")} if proxy.get("password") else {}),
            },
            "description": "账号使用绑定代理",
        }

    async def send_comment_reply_job(self, job_id: int) -> Dict[str, Any]:
        async with self._lock(f"traffic-comment-reply:{int(job_id)}"):
            job = self._traffic_comment_reply_job(job_id)
            if str(job["status"]) == "sent":
                return {"sent": True, "job": job, "platform_response": {"already_sent": True}}
            if str(job["status"]) not in {"queued", "failed"}:
                raise ValueError(f"当前回复任务状态为 {job['status']}，不能发送")
            account = self._account(str(job["account_id"]))
            if self._daily_sent_count(str(account["account_id"])) >= int(job["daily_send_limit"]):
                raise ValueError(f"已达到该任务每日最多发送 {job['daily_send_limit']} 条的限制")
            self._resolve_traffic_network(str(account["account_id"]))
            now = now_beijing_iso()
            with closing(self._connect()) as conn:
                conn.execute(
                    "UPDATE douyin_traffic_comment_reply_jobs SET status = 'sending', attempts = attempts + 1, updated_at = ?, last_error = NULL WHERE id = ?",
                    (now, int(job_id)),
                )
                conn.commit()
            effective_comment = {
                "platform": "douyin",
                "account_id": str(account["account_id"]),
                "video_id": str(job["aweme_id"]),
                "comment_id": str(job["comment_id"]),
                "comment_level": 1,
                "is_author_comment": False,
                "comment_text": str(job.get("comment_text") or ""),
                "commenter_name": str(job.get("commenter_name") or ""),
                "video_title": str(job.get("title") or ""),
            }
            try:
                from fastapi_app.services.comment_reply_service import comment_reply_service

                platform_response = await comment_reply_service._send_douyin_reply(
                    effective_comment,
                    str(job["reply_text"]),
                )
                if not comment_reply_service._is_douyin_reply_success(platform_response):
                    error = str(
                        platform_response.get("error")
                        or platform_response.get("message")
                        or platform_response.get("status_msg")
                        or "抖音未确认评论回复成功"
                    )
                    raise RuntimeError(error)
                sent_at = now_beijing_iso()
                with closing(self._connect()) as conn:
                    conn.execute(
                        "UPDATE douyin_traffic_comment_reply_jobs SET status = 'sent', sent_at = ?, updated_at = ?, last_error = NULL WHERE id = ?",
                        (sent_at, sent_at, int(job_id)),
                    )
                    conn.execute(
                        "UPDATE douyin_traffic_comments SET ai_status = 'sent', ai_error = NULL, updated_at = ? WHERE id = ?",
                        (sent_at, int(job["comment_db_id"])),
                    )
                    conn.commit()
                self._audit(
                    int(job["task_id"]),
                    "traffic_comment_reply_sent",
                    {"comment_id": int(job["comment_db_id"]), "job_id": int(job_id)},
                    video_id=int(job["traffic_video_id"]),
                    job_id=int(job_id),
                )
                return {
                    "sent": True,
                    "job": self._traffic_comment_reply_job(job_id),
                    "platform_response": platform_response,
                }
            except Exception as exc:  # noqa: BLE001
                error = str(exc)[:2000]
                with closing(self._connect()) as conn:
                    conn.execute(
                        "UPDATE douyin_traffic_comment_reply_jobs SET status = 'failed', last_error = ?, updated_at = ? WHERE id = ?",
                        (error, now_beijing_iso(), int(job_id)),
                    )
                    conn.execute(
                        "UPDATE douyin_traffic_comments SET ai_status = 'manual_review', ai_error = ?, updated_at = ? WHERE id = ?",
                        (error, now_beijing_iso(), int(job["comment_db_id"])),
                    )
                    conn.commit()
                self._audit(
                    int(job["task_id"]),
                    "traffic_comment_reply_failed",
                    {"comment_id": int(job["comment_db_id"]), "job_id": int(job_id), "error": error},
                    video_id=int(job["traffic_video_id"]),
                    job_id=int(job_id),
                )
                raise

    def skip_comment_reply_job(self, job_id: int) -> Dict[str, Any]:
        job = self._traffic_comment_reply_job(job_id)
        if str(job["status"]) not in {"queued", "failed"}:
            raise ValueError(f"当前回复任务状态为 {job['status']}，不能跳过")
        now = now_beijing_iso()
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                "UPDATE douyin_traffic_comment_reply_jobs SET status = 'skipped', updated_at = ? WHERE id = ? AND status IN ('queued', 'failed')",
                (now, int(job_id)),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                current = conn.execute(
                    "SELECT status FROM douyin_traffic_comment_reply_jobs WHERE id = ?",
                    (int(job_id),),
                ).fetchone()
                status = str(current["status"]) if current else "不存在"
                raise ValueError(f"当前回复任务状态为 {status}，不能跳过")
            conn.execute(
                "UPDATE douyin_traffic_comments SET ai_status = 'manual_review', updated_at = ? WHERE id = ?",
                (now, int(job["comment_db_id"])),
            )
            conn.commit()
        self._audit(
            int(job["task_id"]),
            "traffic_comment_reply_skipped",
            {"comment_id": int(job["comment_db_id"]), "job_id": int(job_id)},
            video_id=int(job["traffic_video_id"]),
            job_id=int(job_id),
        )
        return self._traffic_comment_reply_job(job_id)

    def list_comments(
        self,
        task_id: int,
        *,
        status: Optional[str] = None,
        limit: int = 500,
    ) -> Dict[str, Any]:
        self.get_task(task_id)
        bound = max(1, min(int(limit), 1000))
        clauses = ["c.task_id = ?"]
        params: List[Any] = [int(task_id)]
        if status:
            clauses.append("filter_status = ?")
            params.append(str(status).strip())
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT c.*, v.aweme_id, v.video_url, v.title, v.author_name, v.cover_url
                FROM douyin_traffic_comments c
                JOIN douyin_traffic_videos v ON v.id = c.video_id
                WHERE {' AND '.join(clauses)}
                ORDER BY c.id DESC LIMIT ?
                """,
                (*params, bound),
            ).fetchall()
        items = [self._decode_traffic_comment(dict(row)) for row in rows]
        return {"total": len(items), "items": items}

    @staticmethod
    def _decode_video(row: sqlite3.Row) -> Dict[str, Any]:
        video = dict(row)
        for key in ("stats_json", "raw_data"):
            raw = video.pop(key, "{}")
            try:
                video[key.replace("_json", "")] = json.loads(raw) if isinstance(raw, str) else raw
            except json.JSONDecodeError:
                video[key.replace("_json", "")] = {}
        return video

    def _audit(self, task_id: int, event_type: str, details: Dict[str, Any], *, video_id: Optional[int] = None, job_id: Optional[int] = None) -> None:
        try:
            with closing(self._connect()) as conn:
                conn.execute(
                    "INSERT INTO douyin_traffic_audit_logs (task_id, video_id, job_id, event_type, details_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (task_id, video_id, job_id, event_type, json.dumps(details, ensure_ascii=False, default=str), now_beijing_iso()),
                )
                conn.commit()
        except Exception as exc:
            logger.warning(f"[DouyinTraffic] audit write failed: {exc}")

    def _set_task_status(self, task_id: int, status: str, *, error: Optional[str] = None, screenshot: Optional[str] = None) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE douyin_traffic_tasks SET status = ?, last_error = ?, last_error_screenshot = ?, updated_at = ? WHERE id = ?",
                (status, error, screenshot, now_beijing_iso(), int(task_id)),
            )
            conn.commit()

    async def _save_error_screenshot(self, page: Any, prefix: str) -> str:
        if page is None:
            return ""
        try:
            TRAFFIC_ERROR_DIR.mkdir(parents=True, exist_ok=True)
            path = TRAFFIC_ERROR_DIR / f"{prefix}_{int(time.time())}.png"
            await page.screenshot(path=str(path), full_page=True)
            return str(path)
        except Exception as exc:
            logger.warning(f"[DouyinTraffic] failed to save screenshot: {exc}")
            return ""

    async def _open_account_browser(self, account: Dict[str, Any]) -> tuple[Any, Any, Any]:
        account_id = str(account.get("account_id") or "").strip()
        network = self._resolve_traffic_network(
            account_id,
            target_host="www.douyin.com",
        )
        storage_state = account.get("cookie") or cookie_manager._read_cookie_file(
            account.get("cookie_file") or account.get("cookieFile") or ""
        )
        if not storage_state:
            raise ValueError("账号 Cookie 不存在或无法读取")

        from fastapi_app.api.v1.account_warmup.router import _build_warmup_launch_kwargs

        launch_kwargs = _build_warmup_launch_kwargs()
        if network.get("proxy"):
            launch_kwargs["proxy"] = network["proxy"]

        playwright = await async_playwright().start()
        try:
            browser, context, _, _ = await create_context_with_policy(
                playwright,
                platform="douyin",
                account_id=account_id,
                headless=False,
                storage_state=storage_state,
                force_ephemeral=True,
                launch_kwargs=launch_kwargs,
                disable_proxy=network.get("mode") != "bound_proxy",
                ignore_policy_proxy=True,
                enable_fingerprint_init_script=False,
                enable_stealth_init_script=False,
                require_fingerprint=True,
            )
            return playwright, browser, context
        except Exception:
            await playwright.stop()
            raise

    async def _collect_search_cards(self, page: Any, keyword: str) -> List[Dict[str, Any]]:
        raw = await page.evaluate(
            """
            (keyword) => {
                const clean = (value) => String(value || '').replace(/\\s+/g, ' ').trim();
                const idFrom = (href) => {
                    const text = decodeURIComponent(String(href || ''));
                    return text.match(/\\/video\\/(\\d+)/)?.[1] || text.match(/[?&]modal_id=(\\d+)/)?.[1] || '';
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
                        if (text.length >= 8 && text.length <= 600 && parent.querySelector('img,video,canvas')) {
                            card = parent;
                        } else if (depth >= 2) {
                            break;
                        }
                    }
                    const image = card.querySelector('img');
                    const author = card.querySelector('a[href*="/user/"], [data-e2e*="user"], [class*="author"], [class*="user"]');
                    const text = clean(card.innerText || card.textContent || anchor.innerText || '');
                    items.push({
                        aweme_id: awemeId,
                        video_url: `https://www.douyin.com/video/${awemeId}`,
                        title: text.slice(0, 500),
                        author_name: clean(author?.innerText || ''),
                        author_id: author?.getAttribute('href') || '',
                        cover_url: image?.currentSrc || image?.src || '',
                        keyword,
                        raw_text: text,
                    });
                }
                return items;
            }
            """,
            keyword,
        )
        return normalize_search_video_candidates(raw if isinstance(raw, list) else [], keyword)

    async def _fetch_traffic_comments(
        self,
        context: Any,
        page: Any,
        aweme_id: str,
        count: int,
    ) -> Dict[str, Any]:
        """Fetch comments through the account browser context and its bound network."""
        douyin_root = Path(settings.BASE_DIR) / "douyin_tiktok_api"
        if str(douyin_root) not in sys.path:
            sys.path.insert(0, str(douyin_root))
        from crawlers.douyin.web.endpoints import DouyinAPIEndpoints
        from crawlers.douyin.web.models import PostComments
        from crawlers.douyin.web.utils import BogusManager

        user_agent = str(await page.evaluate("() => navigator.userAgent") or "Mozilla/5.0")
        params_model = PostComments(aweme_id=str(aweme_id), cursor=0, count=int(count))
        params = params_model.model_dump() if hasattr(params_model, "model_dump") else params_model.dict()
        endpoint = BogusManager.xb_model_2_endpoint(
            DouyinAPIEndpoints.POST_COMMENT,
            params,
            user_agent,
        )
        response = await context.request.get(
            endpoint,
            headers={
                "Accept": "application/json, text/plain, */*",
                "User-Agent": user_agent,
                "Referer": f"https://www.douyin.com/video/{aweme_id}",
            },
            timeout=45000,
        )
        try:
            status = int(response.status)
            if status < 200 or status >= 300:
                raise RuntimeError(f"抖音评论接口返回 HTTP {status}")
            try:
                payload = await response.json()
            except Exception as exc:
                raise RuntimeError("抖音评论接口返回了无法解析的响应") from exc
        finally:
            try:
                await response.dispose()
            except Exception:
                pass
        if not isinstance(payload, dict):
            raise RuntimeError("抖音评论接口返回格式无效")
        status_code = payload.get("status_code")
        if status_code is not None and str(status_code) not in {"0", "200"}:
            raise RuntimeError(f"抖音评论接口失败：status_code={status_code}")
        return payload

    @staticmethod
    def _extract_traffic_comments(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        if not isinstance(payload, dict):
            return []
        candidates = [
            payload.get("comments"),
            (payload.get("data") or {}).get("comments") if isinstance(payload.get("data"), dict) else None,
        ]
        for candidate in candidates:
            if isinstance(candidate, list):
                return [item for item in candidate if isinstance(item, dict)]
        return []

    def _traffic_video_rows(self, task_id: int, video_ids: Optional[Iterable[Any]]) -> List[Dict[str, Any]]:
        selected_ids: List[int] = []
        for value in video_ids or []:
            try:
                selected_ids.append(int(value))
            except (TypeError, ValueError):
                continue
        with closing(self._connect()) as conn:
            if selected_ids:
                placeholders = ", ".join("?" for _ in dict.fromkeys(selected_ids))
                rows = conn.execute(
                    f"SELECT * FROM douyin_traffic_videos WHERE task_id = ? AND id IN ({placeholders}) ORDER BY id DESC",
                    (int(task_id), *dict.fromkeys(selected_ids)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM douyin_traffic_videos WHERE task_id = ? ORDER BY id DESC",
                    (int(task_id),),
                ).fetchall()
        if selected_ids and len(rows) != len(set(selected_ids)):
            raise ValueError("部分视频不属于当前任务")
        return [dict(row) for row in rows]

    async def collect_comments(
        self,
        task_id: int,
        *,
        video_ids: Optional[Iterable[Any]] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        """Collect only first-level comments for selected traffic videos."""
        async with self._lock(f"task-comments:{int(task_id)}"):
            task = self.get_task(task_id)
            videos = self._traffic_video_rows(task_id, video_ids)
            if not videos:
                raise ValueError("当前任务没有可采集评论的目标视频")
            account = self._account(task["account_id"])
            per_video_limit = max(1, min(int(limit), MAX_TRAFFIC_COMMENTS_PER_VIDEO))
            self._set_task_status(task_id, "collecting_comments", error=None, screenshot=None)
            playwright = browser = context = page = None
            errors: List[Dict[str, Any]] = []
            collected_count = matched_count = excluded_count = 0
            processed_videos = 0
            try:
                playwright, browser, context = await self._open_account_browser(account)
                page = await context.new_page()
                for video in videos:
                    try:
                        await page.goto(
                            str(video["video_url"]),
                            wait_until="domcontentloaded",
                            timeout=45000,
                        )
                        await page.wait_for_timeout(1800)
                        payload = await self._fetch_traffic_comments(
                            context,
                            page,
                            str(video["aweme_id"]),
                            per_video_limit,
                        )
                        raw_comments = self._extract_traffic_comments(payload)
                        for raw_comment in raw_comments[:per_video_limit]:
                            normalized = self._normalize_traffic_comment(task, video, raw_comment)
                            if not normalized:
                                continue
                            if int(normalized.get("comment_level") or 1) != 1:
                                continue
                            saved = self._upsert_traffic_comment(normalized)
                            collected_count += 1
                            if saved["filter_status"] == "matched":
                                matched_count += 1
                            if saved["filter_status"] == "excluded":
                                excluded_count += 1
                        processed_videos += 1
                    except Exception as exc:  # noqa: BLE001
                        screenshot = await self._save_error_screenshot(
                            page,
                            f"task_{task_id}_video_{video['id']}_comments_failed",
                        )
                        errors.append(
                            {
                                "video_id": int(video["id"]),
                                "aweme_id": str(video["aweme_id"]),
                                "error": str(exc)[:2000],
                                "screenshot": screenshot or None,
                            }
                        )

                final_status = "ready" if processed_videos else "failed"
                last_error = errors[0]["error"] if errors and final_status == "failed" else None
                last_screenshot = errors[0].get("screenshot") if errors and final_status == "failed" else None
                self._set_task_status(
                    task_id,
                    final_status,
                    error=last_error,
                    screenshot=last_screenshot,
                )
                self._audit(
                    task_id,
                    "comments_collected",
                    {
                        "videos_requested": len(videos),
                        "videos_processed": processed_videos,
                        "comments_collected": collected_count,
                        "matched_count": matched_count,
                        "excluded_count": excluded_count,
                        "errors": errors,
                    },
                )
                return {
                    "task": self.get_task(task_id),
                    "videos_requested": len(videos),
                    "videos_processed": processed_videos,
                    "comments_collected": collected_count,
                    "matched_count": matched_count,
                    "excluded_count": excluded_count,
                    "errors": errors,
                    "comments": self.list_comments(task_id),
                }
            except Exception as exc:
                screenshot = await self._save_error_screenshot(page, f"task_{task_id}_comments_failed")
                self._set_task_status(task_id, "failed", error=str(exc)[:2000], screenshot=screenshot or None)
                self._audit(task_id, "comments_collection_failed", {"error": str(exc)[:2000], "screenshot": screenshot})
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

    async def search_task(self, task_id: int) -> Dict[str, Any]:
        async with self._lock(f"task:{int(task_id)}"):
            task = self.get_task(task_id)
            account = self._account(task["account_id"])
            self._set_task_status(task_id, "searching", error=None, screenshot=None)
            playwright = browser = context = page = None
            all_videos: List[Dict[str, Any]] = []
            try:
                from fastapi_app.api.v1.account_warmup.router import (
                    _search_douyin_keyword,
                    _wait_for_douyin_search_videos_loaded,
                )

                playwright, browser, context = await self._open_account_browser(account)
                page = await context.new_page()
                for keyword in task["keywords"]:
                    if not await _search_douyin_keyword(page, keyword, record_id=f"traffic_task_{task_id}"):
                        raise RuntimeError(f"抖音搜索页打开失败：{keyword}")
                    await _wait_for_douyin_search_videos_loaded(page, timeout_ms=45000)
                    collected: List[Dict[str, Any]] = []
                    for _ in range(4):
                        collected.extend(await self._collect_search_cards(page, keyword))
                        if len(normalize_search_video_candidates(collected, keyword)) >= int(task["max_videos_per_keyword"]):
                            break
                        try:
                            await page.mouse.wheel(0, 850)
                        except Exception:
                            pass
                        await page.wait_for_timeout(1200)
                    all_videos.extend(normalize_search_video_candidates(collected, keyword)[: int(task["max_videos_per_keyword"])])

                all_videos = normalize_search_video_candidates(all_videos, "")
                now = now_beijing_iso()
                with closing(self._connect()) as conn:
                    for video in all_videos:
                        conn.execute(
                            """
                            INSERT INTO douyin_traffic_videos (
                                task_id, keyword, aweme_id, video_url, title, author_name, author_id,
                                cover_url, stats_json, raw_data, status, discovered_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered', ?, ?)
                            ON CONFLICT(task_id, aweme_id) DO UPDATE SET
                                keyword = excluded.keyword,
                                video_url = excluded.video_url,
                                title = COALESCE(NULLIF(excluded.title, ''), title),
                                author_name = COALESCE(NULLIF(excluded.author_name, ''), author_name),
                                author_id = COALESCE(NULLIF(excluded.author_id, ''), author_id),
                                cover_url = COALESCE(NULLIF(excluded.cover_url, ''), cover_url),
                                stats_json = excluded.stats_json,
                                raw_data = excluded.raw_data,
                                updated_at = excluded.updated_at
                            """,
                            (
                                task_id,
                                video["keyword"],
                                video["aweme_id"],
                                video["video_url"],
                                video["title"],
                                video["author_name"],
                                video["author_id"],
                                video["cover_url"],
                                json.dumps(video.get("stats") or {}, ensure_ascii=False),
                                json.dumps(video.get("raw_data") or {}, ensure_ascii=False, default=str),
                                now,
                                now,
                            ),
                        )
                    conn.execute(
                        "UPDATE douyin_traffic_tasks SET status = 'ready', last_error = NULL, last_error_screenshot = NULL, last_searched_at = ?, updated_at = ? WHERE id = ?",
                        (now, now, task_id),
                    )
                    conn.commit()
                self._audit(task_id, "search_completed", {"video_count": len(all_videos)})
                return {"task": self.get_task(task_id), "videos": self.list_videos(task_id), "searched_count": len(all_videos)}
            except Exception as exc:
                screenshot = await self._save_error_screenshot(page, f"task_{task_id}_search_failed")
                error = str(exc)[:2000]
                self._set_task_status(task_id, "failed", error=error, screenshot=screenshot or None)
                self._audit(task_id, "search_failed", {"error": error, "screenshot": screenshot})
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

    def _already_commented_on_video(self, account_id: str, aweme_id: str) -> bool:
        with closing(self._connect()) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
            if "douyin_outbound_comments" not in tables:
                return False
            row = conn.execute(
                """
                SELECT 1 FROM douyin_outbound_comments
                WHERE account_id = ? AND aweme_id = ? AND comment_type = 'comment' AND status != 'deleted'
                LIMIT 1
                """,
                (str(account_id), str(aweme_id)),
            ).fetchone()
        return bool(row)

    def queue_jobs(self, task_id: int, video_ids: Iterable[Any], comment_text: Optional[str] = None) -> Dict[str, Any]:
        task = self.get_task(task_id)
        selected_ids = []
        for value in video_ids:
            try:
                selected_ids.append(int(value))
            except (TypeError, ValueError):
                continue
        if not selected_ids:
            raise ValueError("至少选择一个视频")
        chosen_text = str(comment_text or "").strip()
        if chosen_text and len(chosen_text) > MAX_COMMENT_LENGTH:
            raise ValueError(f"引流评论不能超过{MAX_COMMENT_LENGTH}个字符")
        templates = task["comment_template_items"]
        created: List[Dict[str, Any]] = []
        existing: List[int] = []
        skipped: List[Dict[str, Any]] = []
        now = now_beijing_iso()
        with closing(self._connect()) as conn:
            for index, video_id in enumerate(dict.fromkeys(selected_ids)):
                video = conn.execute(
                    "SELECT * FROM douyin_traffic_videos WHERE id = ? AND task_id = ?",
                    (video_id, task_id),
                ).fetchone()
                if not video:
                    skipped.append({"video_id": video_id, "reason": "视频不属于当前任务"})
                    continue
                prior = conn.execute(
                    "SELECT * FROM douyin_traffic_reply_jobs WHERE task_id = ? AND video_id = ?",
                    (task_id, video_id),
                ).fetchone()
                if prior:
                    existing.append(int(prior["id"]))
                    continue
                if self._already_commented_on_video(task["account_id"], video["aweme_id"]):
                    skipped.append({"video_id": video_id, "reason": "该账号已经在此视频下发布过评论"})
                    continue
                template = templates[index % len(templates)]
                text = chosen_text or str(template["text"])
                image_paths = [] if chosen_text else list(template.get("image_paths") or [])
                cursor = conn.execute(
                    """
                    INSERT INTO douyin_traffic_reply_jobs (
                        task_id, video_id, account_id, comment_text, image_paths_json,
                        status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'pending_review', ?, ?)
                    """,
                    (
                        task_id,
                        video_id,
                        task["account_id"],
                        text,
                        json.dumps(image_paths, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                conn.execute("UPDATE douyin_traffic_videos SET status = 'queued', updated_at = ? WHERE id = ?", (now, video_id))
                created.append(
                    {
                        "job_id": int(cursor.lastrowid),
                        "video_id": video_id,
                        "comment_text": text,
                        "image_paths": image_paths,
                    }
                )
            conn.commit()
        self._audit(task_id, "jobs_queued", {"created": len(created), "existing": len(existing), "skipped": skipped})
        return {"created": created, "existing_job_ids": existing, "skipped": skipped, "jobs": self.list_jobs(task_id)}

    def _daily_sent_count(self, account_id: str) -> int:
        today = now_beijing_iso()[:10]
        with closing(self._connect()) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
            count = 0
            if "douyin_outbound_comments" in tables:
                row = conn.execute(
                    "SELECT COUNT(*) FROM douyin_outbound_comments WHERE account_id = ? AND status != 'deleted' AND created_at LIKE ?",
                    (str(account_id), f"{today}%"),
                ).fetchone()
                count += int(row[0] or 0)
            if "douyin_traffic_comment_reply_jobs" in tables:
                row = conn.execute(
                    "SELECT COUNT(*) FROM douyin_traffic_comment_reply_jobs WHERE account_id = ? AND status = 'sent' AND sent_at LIKE ?",
                    (str(account_id), f"{today}%"),
                ).fetchone()
                count += int(row[0] or 0)
        return count

    async def send_job(self, job_id: int) -> Dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT j.*, t.daily_send_limit, v.aweme_id, v.video_url, v.title
                FROM douyin_traffic_reply_jobs j
                JOIN douyin_traffic_tasks t ON t.id = j.task_id
                JOIN douyin_traffic_videos v ON v.id = j.video_id
                WHERE j.id = ?
                """,
                (int(job_id),),
            ).fetchone()
        if not row:
            raise ValueError("引流评论任务不存在")
        job = dict(row)
        if job["status"] == "sent":
            return {"sent": True, "already_sent": True, "job": job}
        if job["status"] == "sending":
            raise ValueError("该引流评论正在发送，请勿重复操作")
        if job["status"] not in {"pending_review", "failed"}:
            raise ValueError(f"当前任务状态为 {job['status']}，不能发送")
        if self._daily_sent_count(job["account_id"]) >= int(job["daily_send_limit"]):
            raise ValueError(f"已达到该任务每日最多发送 {job['daily_send_limit']} 条的限制")
        account = self._account(job["account_id"])
        if self._already_commented_on_video(job["account_id"], job["aweme_id"]):
            raise ValueError("该账号已经在目标视频下发布过评论，已阻止重复发送")
        self._resolve_traffic_network(str(account["account_id"]))

        lock = self._lock(f"job:{int(job_id)}")
        async with lock:
            with closing(self._connect()) as conn:
                updated = conn.execute(
                    "UPDATE douyin_traffic_reply_jobs SET status = 'sending', attempts = attempts + 1, last_error = NULL, error_screenshot = NULL, updated_at = ? WHERE id = ? AND status IN ('pending_review', 'failed')",
                    (now_beijing_iso(), int(job_id)),
                )
                conn.commit()
            if updated.rowcount != 1:
                raise ValueError("任务状态已变化，请刷新后重试")

            playwright = browser = context = page = None
            try:
                from fastapi_app.api.v1.account_warmup.router import (
                    _open_comment_panel,
                    _send_comment_in_panel,
                )

                playwright, browser, context = await self._open_account_browser(account)
                page = await context.new_page()
                await page.goto(
                    f"https://www.douyin.com/video/{job['aweme_id']}",
                    wait_until="domcontentloaded",
                    timeout=45000,
                )
                await page.wait_for_timeout(2500)
                if not await _open_comment_panel(page, record_id=f"traffic_job_{job_id}"):
                    raise RuntimeError("目标视频评论面板无法打开")
                result = await _send_comment_in_panel(
                    page,
                    str(job["comment_text"]),
                    image_paths=_json_list(job.get("image_paths_json")),
                    account_id=str(job["account_id"]),
                    record_id=f"traffic_job_{job_id}",
                )
                record = result.get("record") if isinstance(result, dict) else None
                if not isinstance(record, dict) or not str(record.get("cid") or "").strip():
                    raise RuntimeError("抖音未返回已发布评论的 CID，已停止标记成功")
                now = now_beijing_iso()
                with closing(self._connect()) as conn:
                    conn.execute(
                        "UPDATE douyin_traffic_reply_jobs SET status = 'sent', cid = ?, outbound_record_id = ?, sent_at = ?, updated_at = ?, last_error = NULL WHERE id = ?",
                        (str(record.get("cid")), record.get("id"), now, now, int(job_id)),
                    )
                    conn.execute("UPDATE douyin_traffic_videos SET status = 'commented', last_error = NULL, updated_at = ? WHERE id = ?", (now, int(job["video_id"])))
                    conn.commit()
                self._audit(int(job["task_id"]), "job_sent", {"cid": record.get("cid")}, video_id=int(job["video_id"]), job_id=int(job_id))
                return {"sent": True, "job": self.get_job(job_id), "platform_result": result}
            except Exception as exc:
                screenshot = await self._save_error_screenshot(page, f"job_{job_id}_send_failed")
                error = str(exc)[:2000]
                with closing(self._connect()) as conn:
                    conn.execute(
                        "UPDATE douyin_traffic_reply_jobs SET status = 'failed', last_error = ?, error_screenshot = ?, updated_at = ? WHERE id = ?",
                        (error, screenshot or None, now_beijing_iso(), int(job_id)),
                    )
                    conn.execute(
                        "UPDATE douyin_traffic_videos SET status = 'failed', last_error = ?, updated_at = ? WHERE id = ?",
                        (error, now_beijing_iso(), int(job["video_id"])),
                    )
                    conn.commit()
                self._audit(int(job["task_id"]), "job_failed", {"error": error, "screenshot": screenshot}, video_id=int(job["video_id"]), job_id=int(job_id))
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

    def get_job(self, job_id: int) -> Dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT j.*, v.aweme_id, v.video_url, v.title, v.author_name, v.cover_url
                FROM douyin_traffic_reply_jobs j JOIN douyin_traffic_videos v ON v.id = j.video_id
                WHERE j.id = ?
                """,
                (int(job_id),),
            ).fetchone()
        if not row:
            raise ValueError("引流评论任务不存在")
        job = dict(row)
        job["image_paths"] = _json_list(job.pop("image_paths_json", []))
        return job

    def skip_job(self, job_id: int) -> Dict[str, Any]:
        job = self.get_job(job_id)
        if str(job["status"]) not in {"pending_review", "failed"}:
            raise ValueError(f"当前引流评论任务状态为 {job['status']}，不能跳过")
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                "UPDATE douyin_traffic_reply_jobs SET status = 'skipped', updated_at = ? WHERE id = ? AND status IN ('pending_review', 'failed')",
                (now_beijing_iso(), int(job_id)),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                current = conn.execute(
                    "SELECT status FROM douyin_traffic_reply_jobs WHERE id = ?",
                    (int(job_id),),
                ).fetchone()
                status = str(current["status"]) if current else "不存在"
                raise ValueError(f"当前引流评论任务状态为 {status}，不能跳过")
            conn.execute(
                "UPDATE douyin_traffic_videos SET status = 'discovered', updated_at = ? WHERE id = ?",
                (now_beijing_iso(), int(job["video_id"])),
            )
            conn.commit()
        self._audit(int(job["task_id"]), "job_skipped", {}, video_id=int(job["video_id"]), job_id=int(job_id))
        return self.get_job(job_id)


douyin_traffic_reply_service = DouyinTrafficReplyService()
