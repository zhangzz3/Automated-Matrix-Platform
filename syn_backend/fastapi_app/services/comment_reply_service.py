import json
import os
import asyncio
import hashlib
import random
import re
import secrets
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from urllib.parse import parse_qs, urlencode, urlparse

from fastapi_app.core.config import settings
from fastapi_app.core.logger import logger
from fastapi_app.core.timezone_utils import now_beijing_iso
from fastapi_app.services.comment_ai_service import CommentAIService
from myUtils.cookie_manager import cookie_manager


DB_PATH = Path(settings.DATABASE_PATH)
SUPPORTED_PLATFORMS = {"douyin"}
DOUYIN_OPENAPI_COMMENT_REPLY_URL = "https://open.douyin.com/item/comment/reply/"
DOUYIN_OPENAPI_AUTHORIZE_URL = "https://open.douyin.com/platform/oauth/connect"
DOUYIN_OPENAPI_ACCESS_TOKEN_URL = "https://open.douyin.com/oauth/access_token/"
DOUYIN_OPENAPI_REFRESH_TOKEN_URL = "https://open.douyin.com/oauth/refresh_token/"
DOUYIN_OPENAPI_DEFAULT_SCOPE = "item.comment"
DOUYIN_OPENAPI_REFRESH_LEEWAY_SECONDS = 3600
DOUYIN_CREATOR_HOME_URL = "https://creator.douyin.com/creator-micro/home"
DOUYIN_CREATOR_COMMENT_URL = "https://creator.douyin.com/creator-micro/interactive/comment"
AI_REPLY_JOB_MAX_ATTEMPTS = 3
AI_REPLY_JOB_STALE_SECONDS = 15 * 60
AI_REPLY_JOB_RETRY_DELAYS = (60, 300)


class AIReplySendBlockedError(ValueError):
    """Raised when a queued AI reply no longer passes the send gate."""


class CommentReplyService:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._auto_task: Optional[asyncio.Task] = None
        self._auto_config: Dict[str, Any] = {}
        self._auto_last_result: Optional[Dict[str, Any]] = None
        self._auto_last_error: Optional[str] = None
        self._operation_locks: Dict[str, asyncio.Lock] = {}
        self.ensure_schema()
        self._comment_ai_service = CommentAIService(self.db_path)
        self._load_persisted_auto_config()

    def ensure_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS comment_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    account_name TEXT,
                    video_id TEXT NOT NULL,
                    video_title TEXT,
                    comment_id TEXT NOT NULL,
                    parent_comment_id TEXT,
                    reply_to_reply_id TEXT,
                    comment_level INTEGER NOT NULL DEFAULT 1,
                    is_author_comment INTEGER NOT NULL DEFAULT 0,
                    commenter_id TEXT,
                    commenter_name TEXT,
                    comment_text TEXT NOT NULL,
                    like_count INTEGER DEFAULT 0,
                    comment_time TEXT,
                    collected_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'new',
                    matched_rule_id INTEGER,
                    suggested_reply TEXT,
                    reply_text TEXT,
                    replied_at TEXT,
                    reply_error TEXT,
                    raw_data TEXT,
                    UNIQUE(platform, account_id, video_id, comment_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS auto_reply_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL DEFAULT 'douyin',
                    account_id TEXT,
                    name TEXT NOT NULL,
                    keywords TEXT NOT NULL DEFAULT '[]',
                    match_mode TEXT NOT NULL DEFAULT 'any',
                    reply_template TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    auto_reply INTEGER NOT NULL DEFAULT 0,
                    priority INTEGER NOT NULL DEFAULT 100,
                    reply_strategy TEXT NOT NULL DEFAULT 'random',
                    next_reply_index INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS auto_delete_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL DEFAULT 'douyin',
                    account_id TEXT,
                    name TEXT NOT NULL,
                    keywords TEXT NOT NULL DEFAULT '[]',
                    match_mode TEXT NOT NULL DEFAULT 'any',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    auto_delete INTEGER NOT NULL DEFAULT 0,
                    priority INTEGER NOT NULL DEFAULT 100,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._ensure_column(conn, "comment_items", "matched_delete_rule_id", "INTEGER")
            self._ensure_column(conn, "comment_items", "deleted_at", "TEXT")
            self._ensure_column(conn, "comment_items", "delete_error", "TEXT")
            self._ensure_column(conn, "comment_items", "account_uid", "TEXT")
            self._ensure_column(conn, "comment_items", "account_sec_uid", "TEXT")
            self._ensure_column(conn, "comment_items", "account_unique_id", "TEXT")
            self._ensure_column(conn, "comment_items", "reply_to_reply_id", "TEXT")
            self._ensure_column(conn, "comment_items", "comment_level", "INTEGER NOT NULL DEFAULT 1")
            self._ensure_column(conn, "comment_items", "is_author_comment", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "comment_items", "ai_status", "TEXT NOT NULL DEFAULT 'not_analyzed'")
            self._ensure_column(conn, "comment_items", "ai_decision", "TEXT")
            self._ensure_column(conn, "comment_items", "ai_intent", "TEXT")
            self._ensure_column(conn, "comment_items", "ai_confidence", "REAL")
            self._ensure_column(conn, "comment_items", "ai_reply", "TEXT")
            self._ensure_column(conn, "comment_items", "ai_risk_flags", "TEXT")
            self._ensure_column(conn, "comment_items", "ai_facts_used", "TEXT")
            self._ensure_column(conn, "comment_items", "ai_reason", "TEXT")
            self._ensure_column(conn, "comment_items", "ai_model_name", "TEXT")
            self._ensure_column(conn, "comment_items", "ai_analyzed_at", "TEXT")
            self._ensure_column(conn, "comment_items", "ai_error", "TEXT")
            self._backfill_comment_account_identity(conn)
            self._ensure_column(conn, "auto_reply_rules", "reply_strategy", "TEXT NOT NULL DEFAULT 'random'")
            self._ensure_column(conn, "auto_reply_rules", "next_reply_index", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "auto_reply_rules", "account_id", "TEXT")
            self._ensure_column(conn, "auto_delete_rules", "account_id", "TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_comment_items_account ON comment_items(platform, account_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_comment_items_video ON comment_items(platform, video_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_comment_items_status ON comment_items(status)"
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_comment_items_parent
                ON comment_items(platform, account_id, video_id, parent_comment_id)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_comment_items_identity
                ON comment_items(platform, video_id, comment_id, status)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_auto_delete_rules_platform
                ON auto_delete_rules(platform, enabled, priority)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_auto_reply_rules_scope
                ON auto_reply_rules(platform, account_id, enabled, priority)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_auto_delete_rules_scope
                ON auto_delete_rules(platform, account_id, enabled, priority)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS comment_ai_reply_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    comment_db_id INTEGER NOT NULL UNIQUE,
                    reply_text TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    sent_at TEXT
                )
                """
            )
            self._ensure_column(conn, "comment_ai_reply_jobs", "next_attempt_at", "TEXT")
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_comment_ai_reply_jobs_status
                ON comment_ai_reply_jobs(status, updated_at)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS comment_ai_auto_reply_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    config_json TEXT NOT NULL DEFAULT '{}',
                    enabled INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS comment_ai_audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    account_id TEXT,
                    video_id TEXT,
                    comment_db_id INTEGER,
                    comment_id TEXT,
                    profile_hash TEXT,
                    model_name TEXT,
                    ai_status TEXT,
                    ai_decision TEXT,
                    risk_flags TEXT NOT NULL DEFAULT '[]',
                    facts_used TEXT NOT NULL DEFAULT '[]',
                    reply_text TEXT,
                    send_status TEXT,
                    error_reason TEXT,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_comment_ai_audit_comment
                ON comment_ai_audit_logs(comment_db_id, created_at)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_comment_ai_audit_scope
                ON comment_ai_audit_logs(platform, account_id, video_id, created_at)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_openapi_tokens (
                    account_id TEXT PRIMARY KEY,
                    open_id TEXT NOT NULL,
                    access_token TEXT NOT NULL,
                    refresh_token TEXT NOT NULL,
                    scope TEXT,
                    expires_at TEXT,
                    refresh_expires_at TEXT,
                    raw_response TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_openapi_oauth_states (
                    state TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_douyin_oauth_states_account ON douyin_openapi_oauth_states(account_id)"
            )
            conn.commit()

    def _ensure_column(self, conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _load_persisted_auto_config(self) -> None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT config_json, enabled FROM comment_ai_auto_reply_config WHERE id = 1"
            ).fetchone()
        if not row:
            return
        try:
            config = json.loads(row["config_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            config = {}
        if not isinstance(config, dict):
            config = {}
        # Older configurations never explicitly opted in to automatic deletion.
        config["auto_delete"] = config.get("auto_delete") is True
        config["enabled"] = bool(row["enabled"])
        self._auto_config = config

    def _persist_auto_config(self, config: Dict[str, Any], *, enabled: bool) -> None:
        persisted_config = dict(config)
        persisted_config["enabled"] = bool(enabled)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO comment_ai_auto_reply_config (id, config_json, enabled, updated_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    config_json = excluded.config_json,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                """,
                (
                    json.dumps(persisted_config, ensure_ascii=False),
                    1 if enabled else 0,
                    now_beijing_iso(),
                ),
            )
            conn.commit()

    @staticmethod
    def _audit_list(value: Any) -> List[str]:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                value = [value]
        if not isinstance(value, (list, tuple)):
            return []
        return [str(item).strip() for item in value if str(item).strip()]

    @staticmethod
    def _profile_hash(profile: Optional[Dict[str, Any]]) -> Optional[str]:
        if not profile:
            return None
        source_hash = str(profile.get("source_hash") or "").strip()
        if source_hash:
            return source_hash
        snapshot = {
            key: profile.get(key)
            for key in (
                "summary",
                "facts",
                "faq",
                "forbidden_claims",
                "missing_facts",
                "confidence",
                "source_text",
                "analysis_scope",
                "video_duration",
                "frame_count",
                "transcript_status",
                "transcript",
            )
        }
        return hashlib.sha256(
            json.dumps(snapshot, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()

    def _audit_profile_for_comment(self, comment: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            return self._ready_profile_for_comment(comment)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[CommentReply] AI审计画像读取失败: {exc}")
            return None

    def _record_ai_audit(
        self,
        *,
        event_type: str,
        comment: Optional[Dict[str, Any]] = None,
        profile: Optional[Dict[str, Any]] = None,
        payload: Optional[Dict[str, Any]] = None,
        reply_text: Optional[str] = None,
        send_status: Optional[str] = None,
        error_reason: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        account_id: Optional[str] = None,
        video_id: Optional[str] = None,
    ) -> None:
        """Persist a redacted AI workflow event without affecting the main action."""
        comment = comment or {}
        payload = payload or {}
        safe_metadata = metadata if isinstance(metadata, dict) else {}
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO comment_ai_audit_logs (
                        event_type, platform, account_id, video_id, comment_db_id,
                        comment_id, profile_hash, model_name, ai_status, ai_decision,
                        risk_flags, facts_used, reply_text, send_status, error_reason,
                        metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(event_type or "unknown").strip() or "unknown",
                        str(comment.get("platform") or "douyin").strip().lower(),
                        str(account_id or comment.get("account_id") or "").strip() or None,
                        str(video_id or comment.get("video_id") or "").strip() or None,
                        comment.get("id"),
                        str(comment.get("comment_id") or "").strip() or None,
                        self._profile_hash(profile),
                        str(payload.get("model_name") or comment.get("ai_model_name") or "").strip() or None,
                        str(payload.get("ai_status") or comment.get("ai_status") or "").strip() or None,
                        str(payload.get("decision") or comment.get("ai_decision") or "").strip() or None,
                        json.dumps(self._audit_list(payload.get("risk_flags") or comment.get("ai_risk_flags")), ensure_ascii=False),
                        json.dumps(self._audit_list(payload.get("facts_used") or comment.get("ai_facts_used")), ensure_ascii=False),
                        str(reply_text if reply_text is not None else payload.get("reply") or comment.get("ai_reply") or "").strip() or None,
                        str(send_status or "").strip() or None,
                        str(error_reason or "").strip() or None,
                        json.dumps(safe_metadata, ensure_ascii=False, default=str),
                        now_beijing_iso(),
                    ),
                )
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[CommentReply] AI审计记录写入失败: {exc}")

    def list_ai_audit_logs(
        self,
        *,
        comment_db_id: Optional[int] = None,
        account_id: Optional[str] = None,
        video_id: Optional[str] = None,
        event_type: Optional[str] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        conditions = ["1 = 1"]
        values: List[Any] = []
        if comment_db_id is not None:
            conditions.append("comment_db_id = ?")
            values.append(int(comment_db_id))
        if account_id:
            conditions.append("account_id = ?")
            values.append(str(account_id).strip())
        if video_id:
            conditions.append("video_id = ?")
            values.append(str(video_id).strip())
        if event_type:
            conditions.append("event_type = ?")
            values.append(str(event_type).strip())
        bounded_limit = max(1, min(int(limit), 500))
        with self._connect() as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM comment_ai_audit_logs WHERE {' AND '.join(conditions)}",
                    values,
                ).fetchone()[0]
                or 0
            )
            rows = conn.execute(
                f"""
                SELECT * FROM comment_ai_audit_logs
                WHERE {' AND '.join(conditions)}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                [*values, bounded_limit],
            ).fetchall()
        items: List[Dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["risk_flags"] = self._audit_list(item.get("risk_flags"))
            item["facts_used"] = self._audit_list(item.get("facts_used"))
            try:
                item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                item["metadata"] = {}
            items.append(item)
        return {"total": total, "items": items}

    def _backfill_comment_account_identity(self, conn: sqlite3.Connection) -> None:
        tables = {
            str(row["name"])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        if "cookie_accounts" in tables:
            conn.execute(
                """
                UPDATE comment_items
                SET account_unique_id = (
                    SELECT NULLIF(cookie_accounts.user_id, '')
                    FROM cookie_accounts
                    WHERE cookie_accounts.account_id = comment_items.account_id
                    LIMIT 1
                )
                WHERE COALESCE(account_unique_id, '') = ''
                  AND EXISTS (
                    SELECT 1 FROM cookie_accounts
                    WHERE cookie_accounts.account_id = comment_items.account_id
                      AND COALESCE(cookie_accounts.user_id, '') != ''
                  )
                """
            )
        if "douyin_outbound_comments" in tables:
            conn.execute(
                """
                UPDATE comment_items
                SET account_uid = COALESCE(
                        NULLIF(account_uid, ''),
                        (
                            SELECT NULLIF(outbound.account_uid, '')
                            FROM douyin_outbound_comments AS outbound
                            WHERE outbound.account_id = comment_items.account_id
                            ORDER BY outbound.id DESC
                            LIMIT 1
                        )
                    ),
                    account_sec_uid = COALESCE(
                        NULLIF(account_sec_uid, ''),
                        (
                            SELECT NULLIF(outbound.account_sec_uid, '')
                            FROM douyin_outbound_comments AS outbound
                            WHERE outbound.account_id = comment_items.account_id
                            ORDER BY outbound.id DESC
                            LIMIT 1
                        )
                    ),
                    account_unique_id = COALESCE(
                        NULLIF(account_unique_id, ''),
                        (
                            SELECT NULLIF(outbound.account_unique_id, '')
                            FROM douyin_outbound_comments AS outbound
                            WHERE outbound.account_id = comment_items.account_id
                            ORDER BY outbound.id DESC
                            LIMIT 1
                        )
                    )
                WHERE COALESCE(account_uid, '') = ''
                   OR COALESCE(account_sec_uid, '') = ''
                   OR COALESCE(account_unique_id, '') = ''
                """
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def list_rules(self, platform: str = "douyin") -> List[Dict[str, Any]]:
        platform = self._normalize_platform(platform)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM auto_reply_rules
                WHERE platform = ?
                ORDER BY enabled DESC, priority ASC, id ASC
                """,
                (platform,),
            ).fetchall()
        return [self._format_rule(dict(row)) for row in rows]

    def create_rule(
        self,
        *,
        platform: str,
        name: str,
        keywords: List[str],
        reply_template: str,
        match_mode: str = "any",
        enabled: bool = True,
        auto_reply: bool = False,
        priority: int = 100,
        reply_strategy: str = "random",
        account_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        platform = self._normalize_platform(platform)
        account_id = self._normalize_rule_account_id(account_id)
        match_mode = (match_mode or "any").strip().lower()
        if match_mode not in {"any", "all", "regex"}:
            raise ValueError("match_mode must be any, all, or regex")
        reply_strategy = (reply_strategy or "random").strip().lower()
        if reply_strategy not in {"random", "sequence"}:
            raise ValueError("reply_strategy must be random or sequence")

        keywords = [str(item).strip() for item in keywords if str(item).strip()]
        if not keywords:
            raise ValueError("keywords cannot be empty")
        if not reply_template.strip():
            raise ValueError("reply_template cannot be empty")

        now = now_beijing_iso()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO auto_reply_rules (
                    platform, account_id, name, keywords, match_mode, reply_template,
                    enabled, auto_reply, priority, reply_strategy, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    platform,
                    account_id,
                    name.strip(),
                    json.dumps(keywords, ensure_ascii=False),
                    match_mode,
                    reply_template.strip(),
                    1 if enabled else 0,
                    1 if auto_reply else 0,
                    int(priority),
                    reply_strategy,
                    now,
                    now,
                ),
            )
            rule_id = cursor.lastrowid
            conn.commit()
            row = conn.execute("SELECT * FROM auto_reply_rules WHERE id = ?", (rule_id,)).fetchone()
        return self._format_rule(dict(row))

    def update_rule(self, rule_id: int, updates: Dict[str, Any]) -> Dict[str, Any]:
        allowed = {
            "name",
            "keywords",
            "match_mode",
            "reply_template",
            "enabled",
            "auto_reply",
            "priority",
            "reply_strategy",
            "account_id",
        }
        fields: List[str] = []
        values: List[Any] = []
        for key, value in updates.items():
            if key not in allowed or (value is None and key != "account_id"):
                continue
            if key == "keywords":
                value = json.dumps(
                    [str(item).strip() for item in value if str(item).strip()],
                    ensure_ascii=False,
                )
            elif key in {"enabled", "auto_reply"}:
                value = 1 if bool(value) else 0
            elif key == "reply_strategy":
                value = str(value).strip().lower()
                if value not in {"random", "sequence"}:
                    raise ValueError("reply_strategy must be random or sequence")
            elif key == "match_mode":
                value = str(value).strip().lower()
                if value not in {"any", "all", "regex"}:
                    raise ValueError("match_mode must be any, all, or regex")
            elif key == "account_id":
                value = self._normalize_rule_account_id(value)
            fields.append(f"{key} = ?")
            values.append(value)

        if not fields:
            return self.get_rule(rule_id)

        fields.append("updated_at = ?")
        values.append(now_beijing_iso())
        values.append(rule_id)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE auto_reply_rules SET {', '.join(fields)} WHERE id = ?",
                values,
            )
            conn.commit()
        return self.get_rule(rule_id)

    def get_rule(self, rule_id: int) -> Dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM auto_reply_rules WHERE id = ?", (rule_id,)).fetchone()
        if not row:
            raise ValueError("rule not found")
        return self._format_rule(dict(row))

    def delete_rule(self, rule_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM auto_reply_rules WHERE id = ?", (rule_id,))
            conn.commit()
        return cursor.rowcount > 0

    def list_delete_rules(self, platform: str = "douyin") -> List[Dict[str, Any]]:
        platform = self._normalize_platform(platform)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM auto_delete_rules
                WHERE platform = ?
                ORDER BY enabled DESC, priority ASC, id ASC
                """,
                (platform,),
            ).fetchall()
        return [self._format_delete_rule(dict(row)) for row in rows]

    def create_delete_rule(
        self,
        *,
        platform: str,
        name: str,
        keywords: List[str],
        match_mode: str = "any",
        enabled: bool = True,
        auto_delete: bool = False,
        priority: int = 100,
        account_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        platform = self._normalize_platform(platform)
        account_id = self._normalize_rule_account_id(account_id)
        match_mode = (match_mode or "any").strip().lower()
        if match_mode not in {"any", "all", "regex"}:
            raise ValueError("match_mode must be any, all, or regex")

        keywords = [str(item).strip() for item in keywords if str(item).strip()]
        if not keywords:
            raise ValueError("keywords cannot be empty")

        now = now_beijing_iso()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO auto_delete_rules (
                    platform, account_id, name, keywords, match_mode, enabled, auto_delete,
                    priority, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    platform,
                    account_id,
                    name.strip(),
                    json.dumps(keywords, ensure_ascii=False),
                    match_mode,
                    1 if enabled else 0,
                    1 if auto_delete else 0,
                    int(priority),
                    now,
                    now,
                ),
            )
            rule_id = cursor.lastrowid
            conn.commit()
            row = conn.execute("SELECT * FROM auto_delete_rules WHERE id = ?", (rule_id,)).fetchone()
        return self._format_delete_rule(dict(row))

    def update_delete_rule(self, rule_id: int, updates: Dict[str, Any]) -> Dict[str, Any]:
        allowed = {"name", "keywords", "match_mode", "enabled", "auto_delete", "priority", "account_id"}
        fields: List[str] = []
        values: List[Any] = []
        for key, value in updates.items():
            if key not in allowed or (value is None and key != "account_id"):
                continue
            if key == "keywords":
                value = json.dumps(
                    [str(item).strip() for item in value if str(item).strip()],
                    ensure_ascii=False,
                )
            elif key in {"enabled", "auto_delete"}:
                value = 1 if bool(value) else 0
            elif key == "match_mode":
                value = str(value).strip().lower()
                if value not in {"any", "all", "regex"}:
                    raise ValueError("match_mode must be any, all, or regex")
            elif key == "account_id":
                value = self._normalize_rule_account_id(value)
            fields.append(f"{key} = ?")
            values.append(value)

        if not fields:
            return self.get_delete_rule(rule_id)

        fields.append("updated_at = ?")
        values.append(now_beijing_iso())
        values.append(rule_id)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE auto_delete_rules SET {', '.join(fields)} WHERE id = ?",
                values,
            )
            conn.commit()
        return self.get_delete_rule(rule_id)

    def get_delete_rule(self, rule_id: int) -> Dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM auto_delete_rules WHERE id = ?", (rule_id,)).fetchone()
        if not row:
            raise ValueError("delete rule not found")
        return self._format_delete_rule(dict(row))

    def delete_delete_rule(self, rule_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM auto_delete_rules WHERE id = ?", (rule_id,))
            conn.commit()
        return cursor.rowcount > 0

    def build_douyin_oauth_authorize_url(
        self,
        *,
        account_id: str,
        redirect_uri: Optional[str] = None,
        scope: Optional[str] = None,
    ) -> Dict[str, Any]:
        account = self._find_account(account_id, "douyin")
        client_key = self._douyin_client_key()
        if not client_key:
            raise ValueError("未配置 DOUYIN_OPEN_CLIENT_KEY，无法生成抖音开放平台授权链接")

        final_redirect_uri = (redirect_uri or self._douyin_redirect_uri()).strip()
        if not final_redirect_uri:
            raise ValueError("未配置 DOUYIN_OPEN_REDIRECT_URI，也没有传入 redirect_uri")

        final_scope = (scope or os.getenv("DOUYIN_OPEN_SCOPE") or DOUYIN_OPENAPI_DEFAULT_SCOPE).strip()
        state = secrets.token_urlsafe(24)
        now = now_beijing_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO douyin_openapi_oauth_states (state, account_id, redirect_uri, scope, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (state, account_id, final_redirect_uri, final_scope, now),
            )
            conn.commit()

        params = {
            "client_key": client_key,
            "response_type": "code",
            "scope": final_scope,
            "redirect_uri": final_redirect_uri,
            "state": state,
        }
        return {
            "account_id": account_id,
            "account_name": account.get("name") or account_id,
            "auth_url": f"{DOUYIN_OPENAPI_AUTHORIZE_URL}?{urlencode(params)}",
            "state": state,
            "scope": final_scope,
            "redirect_uri": final_redirect_uri,
        }

    async def handle_douyin_oauth_callback(
        self,
        *,
        code: str,
        state: Optional[str] = None,
        account_id: Optional[str] = None,
        scopes: Optional[str] = None,
    ) -> Dict[str, Any]:
        code = (code or "").strip()
        if not code:
            raise ValueError("缺少授权码")

        state_row = self._consume_douyin_oauth_state(state) if state else None
        final_account_id = account_id or (state_row or {}).get("account_id")
        if not final_account_id:
            raise ValueError("缺少 account_id，且 state 无法匹配授权账号")

        self._find_account(final_account_id, "douyin")
        token_payload = await self._request_douyin_access_token(code)
        token_data = self._extract_douyin_token_data(token_payload)
        if token_data.get("error_code") not in (None, 0, "0"):
            raise ValueError(self._format_douyin_oauth_error(token_data, "抖音授权换取访问令牌失败"))
        if not token_data.get("access_token") or not token_data.get("open_id") or not token_data.get("refresh_token"):
            raise ValueError(f"抖音授权响应缺少访问令牌、账号授权 ID 或刷新令牌: {token_payload}")

        saved = self._save_douyin_oauth_token(
            account_id=final_account_id,
            token_data=token_data,
            raw_response=token_payload,
            fallback_scope=scopes or (state_row or {}).get("scope") or DOUYIN_OPENAPI_DEFAULT_SCOPE,
        )
        return {
            "account_id": final_account_id,
            "open_id": saved.get("open_id"),
            "scope": saved.get("scope"),
            "expires_at": saved.get("expires_at"),
            "refresh_expires_at": saved.get("refresh_expires_at"),
            "message": "抖音开放平台授权已绑定到账号",
        }

    async def refresh_douyin_oauth_token(self, account_id: str) -> Dict[str, Any]:
        self._find_account(account_id, "douyin")
        binding = self._get_douyin_oauth_binding(account_id)
        if not binding or not binding.get("refresh_token"):
            raise ValueError("该账号尚未绑定抖音开放平台授权，请先生成授权链接并完成授权")
        return await self._refresh_douyin_oauth_binding(account_id, binding)

    def get_douyin_oauth_status(self, account_id: str) -> Dict[str, Any]:
        account = self._find_account(account_id, "douyin")
        binding = self._get_douyin_oauth_binding(account_id)
        config_missing = []
        if not self._douyin_client_key():
            config_missing.append("DOUYIN_OPEN_CLIENT_KEY")
        if not self._douyin_client_secret():
            config_missing.append("DOUYIN_OPEN_CLIENT_SECRET")
        if not self._douyin_redirect_uri():
            config_missing.append("DOUYIN_OPEN_REDIRECT_URI")
        return {
            "account_id": account_id,
            "account_name": account.get("name") or account_id,
            "bound": bool(binding and binding.get("access_token") and binding.get("open_id")),
            "open_id": (binding or {}).get("open_id"),
            "scope": (binding or {}).get("scope"),
            "expires_at": (binding or {}).get("expires_at"),
            "refresh_expires_at": (binding or {}).get("refresh_expires_at"),
            "needs_refresh": self._douyin_token_needs_refresh(binding) if binding else False,
            "config_missing": config_missing,
        }

    def list_comments(
        self,
        *,
        platform: str = "douyin",
        account_id: Optional[str] = None,
        video_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        platform = self._normalize_platform(platform)
        conditions = ["platform = ?"]
        values: List[Any] = [platform]
        # account_id can change when a cookie is rebound. Keep historical rows
        # visible and actionable by also matching the immutable platform user id.
        bound_accounts = self._list_platform_accounts(platform)
        if account_id:
            selected_accounts = [
                item for item in bound_accounts
                if str(item.get("account_id") or "").strip() == str(account_id).strip()
            ]
        else:
            selected_accounts = bound_accounts

        scoped_ids = {
            str(item.get("account_id") or "").strip()
            for item in selected_accounts
            if str(item.get("account_id") or "").strip()
        }
        scoped_unique_ids = {
            str(item.get("user_id") or "").strip()
            for item in selected_accounts
            if str(item.get("user_id") or "").strip()
        }
        scope_clauses = []
        scope_values: List[Any] = []
        if scoped_ids:
            placeholders = ", ".join("?" for _ in scoped_ids)
            scope_clauses.append(f"account_id IN ({placeholders})")
            scope_values.extend(sorted(scoped_ids))
        if scoped_unique_ids:
            placeholders = ", ".join("?" for _ in scoped_unique_ids)
            scope_clauses.append(f"account_unique_id IN ({placeholders})")
            scope_values.extend(sorted(scoped_unique_ids))
        if scope_clauses:
            conditions.append(f"({' OR '.join(scope_clauses)})")
            values.extend(scope_values)
        else:
            conditions.append("1 = 0")
        if video_id:
            conditions.append("video_id = ?")
            values.append(video_id)
        if status:
            conditions.append("status = ?")
            values.append(status)
        bounded_limit = max(1, min(int(limit), 500))
        count_values = list(values)
        values.append(bounded_limit)

        with self._connect() as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM comment_items WHERE {' AND '.join(conditions)}",
                    count_values,
                ).fetchone()[0]
                or 0
            )
            rows = conn.execute(
                f"""
                SELECT comment_items.*,
                       COALESCE(
                           (
                               SELECT COALESCE(NULLIF(video_analytics.thumbnail, ''), NULLIF(video_analytics.cover_url, ''), '')
                               FROM video_analytics
                               WHERE video_analytics.platform = comment_items.platform
                                 AND video_analytics.video_id = comment_items.video_id
                               ORDER BY COALESCE(video_analytics.last_updated, video_analytics.collected_at) DESC
                               LIMIT 1
                           ),
                           ''
                       ) AS video_cover_url
                FROM comment_items
                WHERE {' AND '.join(conditions)}
                ORDER BY COALESCE(comment_time, collected_at) DESC, id DESC
                LIMIT ?
                """,
                values,
            ).fetchall()
        items = [self._format_comment(dict(row)) for row in rows]
        self._repair_stale_profile_gates(items)
        return {"total": total, "items": items}

    def get_ai_profile(self, *, account_id: str, video_id: str) -> Optional[Dict[str, Any]]:
        account_id = str(account_id or "").strip()
        video_id = str(video_id or "").strip()
        identity_account = self._find_account_by_comment_identity(account_id, video_id)
        identity_account_id = str((identity_account or {}).get("account_id") or "").strip()
        if identity_account_id and identity_account_id != account_id:
            profile = self._comment_ai_service.get_profile(
                platform="douyin",
                account_id=identity_account_id,
                video_id=video_id,
            )
            if profile is not None:
                return profile

        profile = self._comment_ai_service.get_profile(
            platform="douyin",
            account_id=account_id,
            video_id=video_id,
        )
        if profile is not None:
            return profile

        if identity_account_id and identity_account_id != account_id:
            return self._comment_ai_service.get_profile(
                platform="douyin",
                account_id=identity_account_id,
                video_id=video_id,
            )
        return None

    def _find_account_by_comment_identity(
        self,
        account_id: str,
        video_id: str,
    ) -> Optional[Dict[str, Any]]:
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT account_unique_id, account_uid, account_sec_uid
                    FROM comment_items
                    WHERE platform = ? AND account_id = ? AND video_id = ?
                    ORDER BY id DESC
                    """,
                    ("douyin", account_id, video_id),
                ).fetchall()
        except sqlite3.OperationalError:
            return None

        for row in rows:
            for key in ("account_unique_id", "account_uid", "account_sec_uid"):
                identity = str(row[key] or "").strip()
                if not identity:
                    continue
                current_account = cookie_manager.get_account_by_user_id(identity, platform="douyin")
                if current_account:
                    return current_account
        return None

    def _ready_profile_for_comment(self, comment: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Resolve a ready profile through current or historical account identity."""
        platform = self._normalize_platform(str(comment.get("platform") or "douyin"))
        video_id = str(comment.get("video_id") or "").strip()
        if not video_id:
            return None

        candidate_account_ids: List[str] = []

        def add_account_id(value: Any) -> None:
            normalized = str(value or "").strip()
            if normalized and normalized not in candidate_account_ids:
                candidate_account_ids.append(normalized)

        def add_identity(value: Any) -> None:
            identity = str(value or "").strip()
            if not identity:
                return
            try:
                account = cookie_manager.get_account_by_user_id(identity, platform=platform)
            except Exception:
                account = None
            if account:
                add_account_id(account.get("account_id"))

        # Current platform identities must win over a stale account_id after rebind.
        for key in ("account_unique_id", "account_uid", "account_sec_uid"):
            add_identity(comment.get(key))
        add_account_id(comment.get("account_id"))

        # Older rows may not contain an identity themselves, while another copy of
        # the same work still does. Use that work-level evidence as a fallback.
        try:
            with self._connect() as conn:
                related_rows = conn.execute(
                    """
                    SELECT account_id, account_unique_id, account_uid, account_sec_uid
                    FROM comment_items
                    WHERE platform = ? AND video_id = ?
                    ORDER BY id DESC
                    LIMIT 200
                    """,
                    (platform, video_id),
                ).fetchall()
        except sqlite3.OperationalError:
            related_rows = []

        for row in related_rows:
            for key in ("account_unique_id", "account_uid", "account_sec_uid"):
                add_identity(row[key])
            add_account_id(row["account_id"])

        for candidate_account_id in candidate_account_ids:
            profile = self._comment_ai_service.get_profile(
                platform=platform,
                account_id=candidate_account_id,
                video_id=video_id,
            )
            if profile and str(profile.get("approval_status") or "").strip().lower() == "ready":
                return profile
        return None

    def _repair_stale_profile_gates(self, items: List[Dict[str, Any]]) -> None:
        stale_ids: List[int] = []
        for item in items:
            if str(item.get("ai_status") or "").strip().lower() != "profile_required":
                continue
            if self._ready_profile_for_comment(item) is None:
                continue
            try:
                stale_ids.append(int(item["id"]))
            except (KeyError, TypeError, ValueError):
                continue

        if not stale_ids:
            return

        self._clear_profile_required_comment_ids(stale_ids)
        for item in items:
            try:
                item_id = int(item["id"])
            except (KeyError, TypeError, ValueError):
                continue
            if item_id not in stale_ids:
                continue
            item.update(
                {
                    "ai_status": "not_analyzed",
                    "ai_decision": None,
                    "ai_intent": None,
                    "ai_confidence": None,
                    "ai_reply": None,
                    "ai_risk_flags": [],
                    "ai_facts_used": [],
                    "ai_reason": None,
                    "ai_model_name": None,
                    "ai_analyzed_at": None,
                    "ai_error": None,
                }
            )

    def save_ai_profile(
        self,
        *,
        account_id: str,
        video_id: str,
        profile: Dict[str, Any],
    ) -> Dict[str, Any]:
        account_id = str(account_id or "").strip()
        video_id = str(video_id or "").strip()
        if not account_id or not video_id:
            raise ValueError("account_id and video_id are required")
        account = self._find_account(account_id, "douyin")
        saved = self._comment_ai_service.save_profile(
            platform="douyin",
            account_id=account_id,
            video_id=video_id,
            profile=profile,
        )
        self._record_ai_audit(
            event_type="profile_confirmed" if saved.get("approval_status") == "ready" else "profile_saved",
            profile=saved,
            account_id=account_id,
            video_id=video_id,
            metadata={"approval_status": saved.get("approval_status")},
        )
        if saved.get("approval_status") == "ready":
            self._reset_profile_required_comments(
                account_id=account_id,
                video_id=video_id,
                account_unique_id=str(account.get("user_id") or "").strip(),
                account_uid=str(account.get("uid") or account.get("douyin_uid") or "").strip(),
                account_sec_uid=str(
                    account.get("sec_uid") or account.get("douyin_sec_uid") or ""
                ).strip(),
            )
        return saved

    def _reset_profile_required_comments(
        self,
        *,
        account_id: str,
        video_id: str,
        account_unique_id: str = "",
        account_uid: str = "",
        account_sec_uid: str = "",
    ) -> None:
        conditions = ["platform = ?", "video_id = ?", "ai_status = 'profile_required'"]
        values: List[Any] = ["douyin", video_id]
        account_conditions = ["account_id = ?"]
        values.append(account_id)
        identity_conditions = [
            ("account_unique_id", account_unique_id),
            ("account_uid", account_uid),
            ("account_sec_uid", account_sec_uid),
        ]
        for column, identity in identity_conditions:
            if identity:
                account_conditions.append(f"{column} = ?")
                values.append(identity)
        conditions.append(f"({' OR '.join(account_conditions)})")
        self._clear_profile_required_comments(conditions, values)

    def _clear_profile_required_comments(self, conditions: List[str], values: List[Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                f"""
                UPDATE comment_items
                SET ai_status = 'not_analyzed',
                    ai_decision = NULL,
                    ai_intent = NULL,
                    ai_confidence = NULL,
                    ai_reply = NULL,
                    ai_risk_flags = NULL,
                    ai_facts_used = NULL,
                    ai_reason = NULL,
                    ai_model_name = NULL,
                    ai_analyzed_at = NULL,
                    ai_error = NULL
                WHERE {' AND '.join(conditions)}
                """,
                values,
            )
            conn.commit()

    def _clear_profile_required_comment_ids(self, comment_ids: List[int]) -> None:
        normalized_ids = [int(item) for item in comment_ids if int(item) > 0]
        if not normalized_ids:
            return
        placeholders = ", ".join("?" for _ in normalized_ids)
        self._clear_profile_required_comments(
            [f"id IN ({placeholders})", "ai_status = 'profile_required'"],
            normalized_ids,
        )

    async def analyze_ai_profile(self, *, account_id: str, video_id: str) -> Dict[str, Any]:
        account_id = str(account_id or "").strip()
        video_id = str(video_id or "").strip()
        if not account_id or not video_id:
            raise ValueError("account_id and video_id are required")
        account = self._resolve_ai_profile_account(account_id, video_id)
        account_id = str(account.get("account_id") or "").strip()
        video: Dict[str, Any] = {
            "platform": "douyin",
            "account_id": account_id,
            "video_id": video_id,
            "title": "",
        }
        try:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT * FROM video_analytics
                    WHERE platform = ? AND account_id = ? AND video_id = ?
                    ORDER BY COALESCE(last_updated, collected_at) DESC
                    LIMIT 1
                    """,
                    ("douyin", account_id, video_id),
                ).fetchone()
                if row:
                    video.update(dict(row))
        except sqlite3.OperationalError:
            pass
        video["account_id"] = account_id
        video["platform"] = "douyin"
        video["video_id"] = video_id
        # Video CDN playback may require the same logged-in browser context as
        # the account. Keep this internal and do not include it in the AI profile.
        video["account_context"] = account
        if not video.get("title"):
            video["title"] = str(account.get("name") or account.get("original_name") or "")
        # An explicit regenerate action must require confirmation again, even
        # when the current video evidence matches the cached profile.
        try:
            profile = await self._comment_ai_service.analyze_product_profile(video, force=True)
        except Exception as exc:  # noqa: BLE001
            self._record_ai_audit(
                event_type="profile_generation_failed",
                account_id=account_id,
                video_id=video_id,
                error_reason=str(exc),
            )
            raise
        self._record_ai_audit(
            event_type="profile_generated",
            profile=profile,
            account_id=account_id,
            video_id=video_id,
            metadata={
                "analysis_scope": profile.get("analysis_scope"),
                "frame_count": profile.get("frame_count"),
                "transcript_status": profile.get("transcript_status"),
            },
        )
        return profile

    def _resolve_ai_profile_account(self, account_id: str, video_id: str) -> Dict[str, Any]:
        identity_account = self._find_account_by_comment_identity(account_id, video_id)
        if identity_account:
            return identity_account
        try:
            return self._find_account(account_id, "douyin")
        except ValueError as exc:
            if str(exc) != "account not found":
                raise

        # Historical comments can retain the ID from before an account was rebound.
        # Resolve that old ID through the platform identity stored with the video.
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT account_unique_id, account_uid, account_sec_uid
                FROM comment_items
                WHERE platform = ? AND account_id = ? AND video_id = ?
                ORDER BY id DESC
                """,
                ("douyin", account_id, video_id),
            ).fetchall()

        for row in rows:
            for key in ("account_unique_id", "account_uid", "account_sec_uid"):
                identity = str(row[key] or "").strip()
                if not identity:
                    continue
                account = cookie_manager.get_account_by_user_id(identity, platform="douyin")
                if account:
                    return account
        raise ValueError("account not found")

    def _update_ai_result(
        self,
        comment_db_id: int,
        *,
        ai_status: str,
        payload: Dict[str, Any],
        error: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE comment_items
                SET ai_status = ?,
                    ai_decision = ?,
                    ai_intent = ?,
                    ai_confidence = ?,
                    ai_reply = ?,
                    ai_risk_flags = ?,
                    ai_facts_used = ?,
                    ai_reason = ?,
                    ai_model_name = ?,
                    ai_analyzed_at = ?,
                    ai_error = ?
                WHERE id = ?
                """,
                (
                    ai_status,
                    payload.get("decision"),
                    payload.get("intent"),
                    payload.get("confidence"),
                    payload.get("reply"),
                    json.dumps(payload.get("risk_flags") or [], ensure_ascii=False),
                    json.dumps(payload.get("facts_used") or [], ensure_ascii=False),
                    payload.get("reason"),
                    payload.get("model_name"),
                    now_beijing_iso(),
                    error,
                    comment_db_id,
                ),
            )
            conn.commit()
        return self.get_comment(comment_db_id)

    async def analyze_comment_with_ai(
        self,
        comment_db_id: int,
        *,
        queue_for_send: bool = False,
        force: bool = False,
    ) -> Dict[str, Any]:
        comment = self.get_comment(comment_db_id)
        if comment["platform"] != "douyin":
            raise ValueError("only douyin comments are supported in this version")
        if int(comment.get("comment_level") or 1) != 1:
            updated = self._update_ai_result(
                comment_db_id,
                ai_status="ignored",
                payload={
                    "decision": "ignore",
                    "intent": "secondary_comment",
                    "confidence": 1.0,
                    "reply": "",
                    "risk_flags": ["secondary_comment"],
                    "facts_used": [],
                    "reason": "仅处理一级评论",
                    "model_name": None,
                },
            )
            self._record_ai_audit(event_type="comment_ignored", comment=updated, payload={
                "decision": "ignore", "intent": "secondary_comment", "reason": "仅处理一级评论"
            }, send_status="ignored")
            return {"comment": updated, "queued": False}
        if comment.get("is_author_comment"):
            updated = self._update_ai_result(
                comment_db_id,
                ai_status="ignored",
                payload={
                    "decision": "ignore",
                    "intent": "author_comment",
                    "confidence": 1.0,
                    "reply": "",
                    "risk_flags": ["author_comment"],
                    "facts_used": [],
                    "reason": "作者评论不自动回复",
                    "model_name": None,
                },
            )
            self._record_ai_audit(event_type="comment_ignored", comment=updated, payload={
                "decision": "ignore", "intent": "author_comment", "reason": "作者评论不自动回复"
            }, send_status="ignored")
            return {"comment": updated, "queued": False}
        if comment.get("status") in {"replied", "deleted"}:
            return {"comment": comment, "queued": False}
        if not force and comment.get("ai_status") in {
            "manual_review",
            "ignored",
            "queued",
            "sent",
            "failed",
        }:
            return {"comment": comment, "queued": False}

        profile = self.get_ai_profile(
            account_id=str(comment.get("account_id") or ""),
            video_id=str(comment.get("video_id") or ""),
        )
        if not profile or profile.get("approval_status") != "ready":
            # A comment can retain an old account_id after the cookie is
            # rebound. Reuse the current account's confirmed profile when the
            # immutable platform identity resolves to that account.
            try:
                current_account = self._find_account_for_comment(comment, "douyin")
            except ValueError:
                current_account = None
            current_account_id = str((current_account or {}).get("account_id") or "").strip()
            if current_account_id and current_account_id != str(comment.get("account_id") or "").strip():
                current_profile = self.get_ai_profile(
                    account_id=current_account_id,
                    video_id=str(comment.get("video_id") or ""),
                )
                if current_profile:
                    profile = current_profile
        if not profile or profile.get("approval_status") != "ready":
            updated = self._update_ai_result(
                comment_db_id,
                ai_status="profile_required",
                payload={
                    "decision": "manual_review",
                    "intent": "profile_required",
                    "confidence": 0.0,
                    "reply": "",
                    "risk_flags": ["profile_not_ready"],
                    "facts_used": [],
                    "reason": "作品商品画像尚未确认，不能自动回复",
                    "model_name": None,
                },
            )
            self._record_ai_audit(
                event_type="comment_blocked_profile",
                comment=updated,
                payload={"decision": "manual_review", "intent": "profile_required", "reason": "作品商品画像尚未确认"},
                send_status="blocked",
            )
            return {"comment": updated, "queued": False}

        try:
            payload = await self._comment_ai_service.analyze_comment(comment, profile)
            status_map = {
                "auto_reply": "approved",
                "manual_review": "manual_review",
                "ignore": "ignored",
            }
            ai_status = status_map.get(payload.get("decision"), "manual_review")
            updated = self._update_ai_result(comment_db_id, ai_status=ai_status, payload=payload)
            self._record_ai_audit(
                event_type="comment_analyzed",
                comment=updated,
                profile=profile,
                payload={**payload, "ai_status": ai_status},
                send_status="approved" if ai_status == "approved" else "manual_review" if ai_status == "manual_review" else "ignored",
                metadata={"queue_for_send": bool(queue_for_send), "force": bool(force)},
            )
            queued = False
            if queue_for_send and ai_status == "approved":
                self.enqueue_ai_reply(comment_db_id, str(payload.get("reply") or ""))
                updated = self._update_ai_result(comment_db_id, ai_status="queued", payload=payload)
                queued = True
            return {"comment": updated, "queued": queued}
        except Exception as exc:  # noqa: BLE001
            updated = self._update_ai_result(
                comment_db_id,
                ai_status="failed",
                payload={
                    "decision": "manual_review",
                    "intent": "analysis_failed",
                    "confidence": 0.0,
                    "reply": "",
                    "risk_flags": ["analysis_failed"],
                    "facts_used": [],
                    "reason": "AI 分析失败，已转人工处理",
                    "model_name": None,
                },
                error=str(exc),
            )
            self._record_ai_audit(
                event_type="comment_analysis_failed",
                comment=updated,
                payload={"decision": "manual_review", "intent": "analysis_failed"},
                send_status="failed",
                error_reason=str(exc),
            )
            return {"comment": updated, "queued": False}

    def _validate_ai_send_gate(self, comment: Dict[str, Any]) -> None:
        """Enforce the AI workflow state again immediately before queueing a send."""
        if int(comment.get("comment_level") or 1) != 1:
            raise ValueError("仅一级评论可以进入 AI 回复队列")
        if comment.get("is_author_comment") or comment.get("status") in {"replied", "deleted"}:
            raise ValueError("该评论当前不能进入 AI 回复队列")
        ai_status = str(comment.get("ai_status") or "").strip().lower()
        if ai_status not in {"approved", "manual_review"}:
            raise ValueError("AI 分析尚未完成或当前不允许发送")
        profile = self._ready_profile_for_comment(comment)
        if not profile:
            raise ValueError("作品商品画像尚未确认，不能发送 AI 回复")

    def _validate_ai_send_execution_gate(self, comment: Dict[str, Any]) -> None:
        """Re-check mutable AI state immediately before a queued reply is sent."""
        if int(comment.get("comment_level") or 1) != 1:
            raise AIReplySendBlockedError("评论已不是一级评论")
        if comment.get("is_author_comment"):
            raise AIReplySendBlockedError("作者评论不允许自动回复")
        if comment.get("status") == "deleted":
            raise AIReplySendBlockedError("评论已删除")
        ai_status = str(comment.get("ai_status") or "").strip().lower()
        if ai_status != "queued":
            raise AIReplySendBlockedError("AI回复任务状态已变化，请重新分析或批准")
        if not self._ready_profile_for_comment(comment):
            raise AIReplySendBlockedError("作品商品画像尚未确认")

    @staticmethod
    def _is_retryable_ai_send_error(error: BaseException) -> bool:
        text = str(error or "").strip().lower()
        if not text:
            return False
        non_retryable_markers = (
            "401",
            "403",
            "登录",
            "未登录",
            "cookie",
            "验证码",
            "风控",
            "权限",
            "账号",
        )
        if any(marker in text for marker in non_retryable_markers):
            return False
        retryable_markers = (
            "timeout",
            "timed out",
            "connection",
            "network",
            "reset",
            "502",
            "503",
            "504",
            "name_not_resolved",
            "暂时",
            "连接",
            "网络",
        )
        return any(marker in text for marker in retryable_markers)

    def _recover_stale_ai_reply_jobs(self) -> int:
        now = datetime.now(timezone.utc)
        beijing = timezone(timedelta(hours=8))
        cutoff = (now - timedelta(seconds=AI_REPLY_JOB_STALE_SECONDS)).astimezone(beijing)
        cutoff_text = cutoff.isoformat(timespec="seconds")
        now_text = now_beijing_iso()
        error_text = "发送任务中断且状态超时，请先确认平台是否已回复，再重新分析或发送"
        with self._connect() as conn:
            stale_ids = [
                int(row["comment_db_id"])
                for row in conn.execute(
                    """
                    SELECT comment_db_id
                    FROM comment_ai_reply_jobs
                    WHERE status = 'sending' AND updated_at < ?
                    """,
                    (cutoff_text,),
                ).fetchall()
            ]
            if not stale_ids:
                return 0
            placeholders = ", ".join("?" for _ in stale_ids)
            conn.execute(
                f"""
                UPDATE comment_ai_reply_jobs
                SET status = 'failed', last_error = ?, next_attempt_at = NULL, updated_at = ?
                WHERE comment_db_id IN ({placeholders}) AND status = 'sending'
                """,
                [error_text, now_text, *stale_ids],
            )
            conn.execute(
                f"""
                UPDATE comment_items
                SET ai_status = 'manual_review', ai_error = ?
                WHERE id IN ({placeholders})
                """,
                [error_text, *stale_ids],
            )
            conn.commit()
        for comment_db_id in stale_ids:
            try:
                self._record_ai_audit(
                    event_type="reply_stale_timeout",
                    comment=self.get_comment(comment_db_id),
                    send_status="manual_review",
                    error_reason=error_text,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[CommentReply] AI超时审计记录失败: {exc}")
        return len(stale_ids)

    def enqueue_ai_reply(self, comment_db_id: int, reply_text: str) -> Dict[str, Any]:
        reply_text = str(reply_text or "").strip()
        if not reply_text:
            raise ValueError("AI reply text cannot be empty")
        comment = self.get_comment(comment_db_id)
        self._validate_ai_send_gate(comment)
        now = now_beijing_iso()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT status, reply_text FROM comment_ai_reply_jobs WHERE comment_db_id = ?",
                (comment_db_id,),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO comment_ai_reply_jobs (
                    comment_db_id, reply_text, status, attempts, last_error, created_at, updated_at
                ) VALUES (?, ?, 'pending', 0, NULL, ?, ?)
                ON CONFLICT(comment_db_id) DO UPDATE SET
                    reply_text = CASE
                        WHEN comment_ai_reply_jobs.status IN ('sent', 'sending')
                            THEN comment_ai_reply_jobs.reply_text
                        ELSE excluded.reply_text
                    END,
                    status = CASE
                        WHEN comment_ai_reply_jobs.status IN ('sent', 'sending') THEN comment_ai_reply_jobs.status
                        ELSE 'pending'
                    END,
                    last_error = NULL,
                    next_attempt_at = NULL,
                    updated_at = excluded.updated_at
                """,
                (comment_db_id, reply_text, now, now),
            )
            job_row = conn.execute(
                "SELECT status, reply_text FROM comment_ai_reply_jobs WHERE comment_db_id = ?",
                (comment_db_id,),
            ).fetchone()
            job_status = str(job_row["status"] or "pending")
            job_reply_text = str(job_row["reply_text"] or reply_text)
            if job_status not in {"sent", "sending"}:
                conn.execute(
                    "UPDATE comment_items SET ai_status = 'queued', ai_error = NULL WHERE id = ?",
                    (comment_db_id,),
                )
            conn.commit()
        deduplicated = bool(existing and str(existing["status"] or "") in {"sent", "sending"})
        if not deduplicated:
            self._record_ai_audit(
                event_type="reply_queued",
                comment=self.get_comment(comment_db_id),
                profile=self._audit_profile_for_comment(comment),
                payload={
                    "decision": comment.get("ai_decision"),
                    "intent": comment.get("ai_intent"),
                    "confidence": comment.get("ai_confidence"),
                    "risk_flags": comment.get("ai_risk_flags"),
                    "facts_used": comment.get("ai_facts_used"),
                    "model_name": comment.get("ai_model_name"),
                },
                reply_text=job_reply_text,
                send_status="queued",
            )
        return {
            "comment_db_id": comment_db_id,
            "status": job_status,
            "reply_text": job_reply_text,
            "deduplicated": deduplicated,
        }

    async def process_ai_reply_jobs(
        self,
        *,
        account_id: Optional[str] = None,
        limit: int = 20,
    ) -> Dict[str, int]:
        processed = 0
        sent = 0
        failed = 0
        retry_scheduled = 0
        bounded_limit = max(1, min(int(limit), 100))
        self._recover_stale_ai_reply_jobs()
        while processed < bounded_limit:
            now_text = now_beijing_iso()
            conditions = [
                "jobs.status = 'pending'",
                "(jobs.next_attempt_at IS NULL OR jobs.next_attempt_at <= ?)",
                "items.comment_level = 1",
                "items.is_author_comment = 0",
            ]
            values: List[Any] = [now_text]
            if account_id and not self._is_all_accounts_target(account_id):
                conditions.append("items.account_id = ?")
                values.append(str(account_id).strip())
            with self._connect() as conn:
                row = conn.execute(
                    f"""
                    SELECT jobs.id AS job_id, jobs.comment_db_id, jobs.reply_text, jobs.attempts
                    FROM comment_ai_reply_jobs AS jobs
                    JOIN comment_items AS items ON items.id = jobs.comment_db_id
                    WHERE {' AND '.join(conditions)}
                    ORDER BY jobs.created_at ASC, jobs.id ASC
                    LIMIT 1
                    """,
                    values,
                ).fetchone()
                if not row:
                    break
                updated = conn.execute(
                    """
                    UPDATE comment_ai_reply_jobs
                    SET status = 'sending', attempts = attempts + 1, next_attempt_at = NULL, updated_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (now_beijing_iso(), row["job_id"]),
                )
                conn.commit()
            if not updated.rowcount:
                continue
            processed += 1
            try:
                result = await self.reply_to_comment(
                    int(row["comment_db_id"]),
                    reply_text=str(row["reply_text"]),
                    send=True,
                    ai_job=True,
                )
                if not result.get("sent"):
                    raise RuntimeError(
                        str((result.get("comment") or {}).get("reply_error") or "平台未确认回复成功")
                    )
                with self._connect() as conn:
                    conn.execute(
                        """
                        UPDATE comment_ai_reply_jobs
                        SET status = 'sent', last_error = NULL, sent_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (now_beijing_iso(), now_beijing_iso(), row["job_id"]),
                    )
                    conn.execute(
                        "UPDATE comment_items SET ai_status = 'sent', ai_error = NULL WHERE id = ?",
                        (row["comment_db_id"],),
                    )
                    conn.commit()
                sent_comment = self.get_comment(int(row["comment_db_id"]))
                platform_response = result.get("platform_response") or {}
                self._record_ai_audit(
                    event_type="reply_sent",
                    comment=sent_comment,
                    profile=self._audit_profile_for_comment(sent_comment),
                    payload={
                        "decision": sent_comment.get("ai_decision"),
                        "intent": sent_comment.get("ai_intent"),
                        "confidence": sent_comment.get("ai_confidence"),
                        "risk_flags": sent_comment.get("ai_risk_flags"),
                        "facts_used": sent_comment.get("ai_facts_used"),
                        "model_name": sent_comment.get("ai_model_name"),
                    },
                    reply_text=str(row["reply_text"]),
                    send_status="sent",
                    metadata={
                        "attempt": int(row["attempts"] or 0) + 1,
                        "provider": platform_response.get("provider"),
                        "http_status": platform_response.get("http_status"),
                        "status_code": platform_response.get("status_code"),
                    },
                )
                sent += 1
            except Exception as exc:  # noqa: BLE001
                attempts = int(row["attempts"] or 0) + 1
                retryable = self._is_retryable_ai_send_error(exc)
                schedule_retry = retryable and attempts < AI_REPLY_JOB_MAX_ATTEMPTS
                next_attempt_at = None
                job_status = "failed"
                ai_status = "failed"
                error_text = str(exc)
                current_comment = self.get_comment(int(row["comment_db_id"]))
                blocked_before_send = isinstance(exc, AIReplySendBlockedError)
                if blocked_before_send:
                    ai_status = "manual_review"
                    error_text = f"发送前校验未通过：{exc}"
                if schedule_retry:
                    delay_index = min(attempts - 1, len(AI_REPLY_JOB_RETRY_DELAYS) - 1)
                    next_attempt_at = (
                        datetime.now(timezone.utc) + timedelta(seconds=AI_REPLY_JOB_RETRY_DELAYS[delay_index])
                    ).astimezone(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
                    job_status = "pending"
                    ai_status = "queued"
                    error_text = f"临时发送失败，将于 {next_attempt_at} 重试：{exc}"
                with self._connect() as conn:
                    conn.execute(
                        """
                        UPDATE comment_ai_reply_jobs
                        SET status = ?, last_error = ?, next_attempt_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (job_status, error_text, next_attempt_at, now_beijing_iso(), row["job_id"]),
                    )
                    conn.execute(
                        "UPDATE comment_items SET ai_status = ?, ai_error = ? WHERE id = ?",
                        (ai_status, error_text, row["comment_db_id"]),
                    )
                    conn.commit()
                failed_comment = self.get_comment(int(row["comment_db_id"]))
                self._record_ai_audit(
                    event_type=(
                        "reply_blocked_before_send"
                        if blocked_before_send
                        else "reply_retry_scheduled"
                        if schedule_retry
                        else "reply_failed"
                    ),
                    comment=failed_comment,
                    profile=self._audit_profile_for_comment(failed_comment),
                    payload={
                        "decision": failed_comment.get("ai_decision"),
                        "intent": failed_comment.get("ai_intent"),
                        "confidence": failed_comment.get("ai_confidence"),
                        "risk_flags": failed_comment.get("ai_risk_flags"),
                        "facts_used": failed_comment.get("ai_facts_used"),
                        "model_name": failed_comment.get("ai_model_name"),
                    },
                    reply_text=str(row["reply_text"]),
                    send_status="blocked" if blocked_before_send else "retry_scheduled" if schedule_retry else "failed",
                    error_reason=str(exc),
                    metadata={
                        "attempt": attempts,
                        "next_attempt_at": next_attempt_at,
                        "retryable": retryable,
                    },
                )
                if schedule_retry:
                    retry_scheduled += 1
                else:
                    failed += 1
        result = {"processed": processed, "sent": sent, "failed": failed}
        if retry_scheduled:
            result["retry_scheduled"] = retry_scheduled
        return result

    async def approve_ai_reply(
        self,
        comment_db_id: int,
        *,
        reply_text: Optional[str] = None,
        send_now: bool = False,
    ) -> Dict[str, Any]:
        comment = self.get_comment(comment_db_id)
        if int(comment.get("comment_level") or 1) != 1:
            raise ValueError("仅一级评论可以批准 AI 回复")
        self._validate_ai_send_gate(comment)
        text = str(reply_text or comment.get("ai_reply") or "").strip()
        job = self.enqueue_ai_reply(comment_db_id, text)
        if not job.get("deduplicated"):
            self._update_ai_result(
                comment_db_id,
                ai_status="queued",
                payload={
                    "decision": "auto_reply",
                    "intent": comment.get("ai_intent") or "manual_approved",
                    "confidence": comment.get("ai_confidence"),
                    "reply": text,
                    "risk_flags": comment.get("ai_risk_flags") or [],
                    "facts_used": comment.get("ai_facts_used") or [],
                    "reason": comment.get("ai_reason") or "人工批准发送",
                    "model_name": comment.get("ai_model_name"),
                },
            )
        approved_comment = self.get_comment(comment_db_id)
        self._record_ai_audit(
            event_type="manual_approved",
            comment=approved_comment,
            profile=self._audit_profile_for_comment(approved_comment),
            payload={
                "decision": "auto_reply",
                "intent": approved_comment.get("ai_intent") or "manual_approved",
                "confidence": approved_comment.get("ai_confidence"),
                "risk_flags": approved_comment.get("ai_risk_flags"),
                "facts_used": approved_comment.get("ai_facts_used"),
                "model_name": approved_comment.get("ai_model_name"),
            },
            reply_text=text,
            send_status="queued",
            metadata={"send_now": bool(send_now)},
        )
        execution = (
            await self.process_ai_reply_jobs(account_id=comment.get("account_id"), limit=1)
            if send_now
            else {"processed": 0, "sent": 0, "failed": 0}
        )
        return {"job": job, "execution": execution, "comment": self.get_comment(comment_db_id)}

    async def sync_douyin_comments(
        self,
        *,
        account_id: Optional[str] = None,
        video_id: Optional[str] = None,
        limit: int = 20,
        auto_reply: bool = False,
        ai_reply: bool = False,
        auto_delete: bool = False,
    ) -> Dict[str, Any]:
        # AI mode owns the send decision. Do not let the legacy keyword path
        # send before the AI risk gate has completed.
        if ai_reply:
            auto_reply = False
        if self._is_all_accounts_target(account_id):
            accounts = self._list_platform_accounts("douyin")
            if not accounts:
                raise ValueError("no douyin accounts found")

            account_results: List[Dict[str, Any]] = []
            synced_items: List[Dict[str, Any]] = []
            errors: List[Dict[str, str]] = []
            for account in accounts:
                current_id = str(account.get("account_id") or "")
                try:
                    result = await self._sync_single_douyin_account(
                        account_id=current_id,
                        video_id=video_id,
                        limit=limit,
                        auto_reply=auto_reply,
                        ai_reply=ai_reply,
                        auto_delete=auto_delete,
                    )
                    account_results.append(
                        {
                            "account_id": current_id,
                            "account_name": account.get("name") or account.get("original_name") or current_id,
                            "video_count": result.get("video_count", 0),
                            "synced_count": result.get("synced_count", 0),
                            "level1_count": result.get("level1_count", 0),
                            "level2_count": result.get("level2_count", 0),
                            "auto_reply_count": result.get("auto_reply_count", 0),
                            "auto_delete_count": result.get("auto_delete_count", 0),
                        }
                    )
                    synced_items.extend(result.get("items") or [])
                except Exception as exc:  # noqa: BLE001
                    error = str(exc)
                    errors.append({"account_id": current_id, "error": error})
                    logger.warning(f"[CommentReply] sync failed for {current_id}: {error}")

            success_count = len(account_results)
            failed_count = len(errors)
            sync_status = "partial" if success_count and failed_count else "failed" if failed_count else "success"
            error_summary = None
            if errors:
                prefix = "部分账号同步失败" if success_count else "全部账号同步失败"
                details = "；".join(str(item["error"]) for item in errors[:3])
                error_summary = f"{prefix}（成功 {success_count} 个，失败 {failed_count} 个）：{details}"
            return {
                "account_id": "all",
                "account_ids": [str(account.get("account_id") or "") for account in accounts],
                "platform": "douyin",
                "account_count": len(accounts),
                "video_count": sum(item.get("video_count", 0) for item in account_results),
                "synced_count": len(synced_items),
                "level1_count": sum(item.get("level1_count", 0) for item in account_results),
                "level2_count": sum(item.get("level2_count", 0) for item in account_results),
                "auto_reply_count": sum(item.get("auto_reply_count", 0) for item in account_results),
                "auto_delete_count": sum(item.get("auto_delete_count", 0) for item in account_results),
                "last_sync_at": now_beijing_iso(),
                "items": synced_items,
                "accounts": account_results,
                "errors": errors,
                "sync_status": sync_status,
                "success_count": success_count,
                "failed_count": failed_count,
                "error_summary": error_summary,
            }

        return await self._sync_single_douyin_account(
            account_id=str(account_id or "").strip(),
            video_id=video_id,
            limit=limit,
            auto_reply=auto_reply,
            ai_reply=ai_reply,
            auto_delete=auto_delete,
        )

    async def _sync_single_douyin_account(
        self,
        *,
        account_id: str,
        video_id: Optional[str] = None,
        limit: int = 20,
        auto_reply: bool = False,
        ai_reply: bool = False,
        auto_delete: bool = False,
    ) -> Dict[str, Any]:
        account = self._find_account(account_id, "douyin")
        cookie_header = self._cookie_header_for_account(account)
        if not cookie_header:
            raise ValueError("account cookie is missing or empty")

        videos = self._target_videos(account_id=account_id, platform="douyin", video_id=video_id, limit=limit)
        if not videos:
            return {
                "account_id": account_id,
                "platform": "douyin",
                "video_count": 0,
                "synced_count": 0,
                "level1_count": 0,
                "level2_count": 0,
                "auto_reply_count": 0,
                "auto_delete_count": 0,
                "last_sync_at": now_beijing_iso(),
                "items": [],
                "message": "No local Douyin videos found. Sync video data first.",
            }

        crawler = await self._build_douyin_crawler(cookie_header)
        synced: List[Dict[str, Any]] = []
        level1_count = 0
        level2_count = 0
        auto_reply_count = 0
        auto_delete_count = 0
        per_video_limit = max(1, min(int(limit), 100))

        for video in videos:
            payload = await crawler.fetch_video_comments(
                aweme_id=str(video["video_id"]),
                cursor=0,
                count=per_video_limit,
            )
            comments = self._extract_douyin_comments(payload)
            for comment in comments[:per_video_limit]:
                normalized = self._normalize_douyin_comment(account, video, comment)
                if not normalized:
                    continue
                saved, replied, deleted = await self._save_synced_douyin_comment(
                    normalized,
                    auto_reply=auto_reply,
                    ai_reply=ai_reply,
                    auto_delete=auto_delete,
                )
                synced.append(saved)
                level1_count += 1
                auto_reply_count += replied
                auto_delete_count += deleted

                try:
                    replies = await self._fetch_douyin_comment_replies(
                        crawler,
                        video_id=str(video["video_id"]),
                        parent_comment=comment,
                        count=min(per_video_limit, 20),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "[CommentReply] secondary comment sync failed "
                        f"account={account_id} video={video['video_id']} "
                        f"parent={normalized['comment_id']}: {exc}"
                    )
                    replies = self._extract_embedded_douyin_replies(comment)

                for reply in replies:
                    normalized_reply = self._normalize_douyin_comment(
                        account,
                        video,
                        reply,
                        parent_comment_id=normalized["comment_id"],
                        comment_level=2,
                    )
                    if not normalized_reply:
                        continue
                    saved_reply, replied, deleted = await self._save_synced_douyin_comment(
                        normalized_reply,
                        auto_reply=False,
                        ai_reply=False,
                        auto_delete=auto_delete,
                    )
                    synced.append(saved_reply)
                    level2_count += 1
                    auto_reply_count += replied
                    auto_delete_count += deleted

        interaction_jobs = {"sent": 0, "uncertain": 0, "failed": 0, "skipped": 0}
        try:
            from fastapi_app.services.interaction_service import dispatch_pending_jobs

            interaction_jobs = await dispatch_pending_jobs()
        except Exception as exc:  # pragma: no cover - optional interaction layer
            logger.warning(f"[CommentReply] unified interaction jobs failed: {exc}")

        return {
            "account_id": account_id,
            "platform": "douyin",
            "video_count": len(videos),
            "synced_count": len(synced),
            "level1_count": level1_count,
            "level2_count": level2_count,
            "auto_reply_count": auto_reply_count,
            "auto_delete_count": auto_delete_count,
            "interaction_jobs": interaction_jobs,
            "last_sync_at": now_beijing_iso(),
            "items": synced,
        }

    async def _save_synced_douyin_comment(
        self,
        normalized: Dict[str, Any],
        *,
        auto_reply: bool,
        ai_reply: bool = False,
        auto_delete: bool = False,
    ) -> tuple[Dict[str, Any], int, int]:
        delete_rule: Optional[Dict[str, Any]] = None
        rule: Optional[Dict[str, Any]] = None
        is_first_level = self._safe_int(normalized.get("comment_level")) <= 1
        if not normalized.get("is_author_comment"):
            delete_rule = self._match_delete_rule(
                "douyin",
                normalized["comment_text"],
                account_id=normalized["account_id"],
            )
            rule = None if delete_rule else self._match_rule(
                "douyin",
                normalized["comment_text"],
                account_id=normalized["account_id"],
            )
            if delete_rule:
                normalized["matched_delete_rule_id"] = delete_rule["id"]
                normalized["status"] = "delete_pending"
            elif rule:
                normalized["matched_rule_id"] = rule["id"]
                normalized["suggested_reply"] = self._render_reply(rule, normalized)
                normalized["status"] = "suggested"

        saved = self._upsert_comment(normalized)
        # 统一互动任务只处理没有启用旧版评论自动回复开关的同步轮次，
        # 避免同一条评论同时被两套规则重复发送。
        if is_first_level and not auto_reply and not ai_reply and not delete_rule:
            try:
                from fastapi_app.services.interaction_service import process_comment_event

                process_comment_event(saved)
            except Exception as exc:  # pragma: no cover - optional interaction layer
                logger.warning(f"[CommentReply] unified interaction event failed: {exc}")
        # Matching a rule can suggest deletion; executing it requires both opt-ins.
        if auto_delete and delete_rule and delete_rule.get("auto_delete") and saved.get("status") != "deleted":
            try:
                delete_result = await self.delete_comment(saved["id"])
                if delete_result.get("deleted"):
                    saved = delete_result.get("comment") or self.get_comment(saved["id"])
                    return saved, 0, 1
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[CommentReply] auto delete failed: {exc}")
                saved = self.get_comment(saved["id"])
            return saved, 0, 0

        if (
            auto_reply
            and is_first_level
            and rule
            and rule.get("auto_reply")
            and saved.get("status") != "replied"
        ):
            try:
                reply_result = await self.reply_to_comment(
                    saved["id"],
                    reply_text=saved.get("suggested_reply") or "",
                    send=True,
                )
                if reply_result.get("sent"):
                    saved = reply_result.get("comment") or self.get_comment(saved["id"])
                    return saved, 1, 0
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[CommentReply] auto reply failed: {exc}")
                saved = self.get_comment(saved["id"])
        if ai_reply and is_first_level and not delete_rule and saved.get("status") != "replied":
            await self.analyze_comment_with_ai(saved["id"], queue_for_send=True)
            saved = self.get_comment(saved["id"])
        return saved, 0, 0

    async def start_auto_reply_worker(
        self,
        *,
        account_id: Optional[str] = None,
        video_id: Optional[str] = None,
        limit: int = 20,
        interval_seconds: int = 300,
        ai_reply: bool = False,
        auto_delete: bool = False,
    ) -> Dict[str, Any]:
        all_accounts = self._is_all_accounts_target(account_id)
        account_ids: List[str] = []
        if all_accounts:
            accounts = self._list_platform_accounts("douyin")
            if not accounts:
                raise ValueError("no douyin accounts found")
            account_ids = [str(account.get("account_id") or "") for account in accounts]
        else:
            self._find_account(str(account_id or "").strip(), "douyin")
            account_ids = [str(account_id or "").strip()]
        interval_seconds = max(60, min(int(interval_seconds or 300), 86400))
        limit = max(1, min(int(limit or 20), 100))
        if self._auto_task and not self._auto_task.done():
            await self.stop_auto_reply_worker()
        self._auto_config = {
            "account_id": "all" if all_accounts else account_ids[0],
            "account_ids": account_ids,
            "all_accounts": all_accounts,
            "video_id": (video_id or "").strip() or None,
            "limit": limit,
            "interval_seconds": interval_seconds,
            "ai_reply": bool(ai_reply),
            "auto_delete": bool(auto_delete),
            "started_at": now_beijing_iso(),
            "enabled": True,
        }
        self._persist_auto_config(self._auto_config, enabled=True)
        self._auto_last_result = None
        self._auto_last_error = None
        self._auto_task = asyncio.create_task(self._auto_reply_loop())
        return self.get_auto_reply_status()

    async def stop_auto_reply_worker(self) -> Dict[str, Any]:
        if self._auto_task and not self._auto_task.done():
            self._auto_task.cancel()
            try:
                await self._auto_task
            except asyncio.CancelledError:
                pass
        self._auto_task = None
        self._auto_config["enabled"] = False
        self._persist_auto_config(self._auto_config, enabled=False)
        return self.get_auto_reply_status()

    async def restore_persisted_auto_reply_worker(self) -> Dict[str, Any]:
        """Restore an enabled worker after a backend restart without changing its data scope."""
        if not self._auto_config.get("enabled"):
            return self.get_auto_reply_status()
        if self._auto_task and not self._auto_task.done():
            return self.get_auto_reply_status()
        try:
            if self._is_all_accounts_target(self._auto_config.get("account_id")):
                if not self._list_platform_accounts("douyin"):
                    raise ValueError("no douyin accounts found")
            else:
                self._find_account(str(self._auto_config.get("account_id") or "").strip(), "douyin")
            self._auto_config["restored_at"] = now_beijing_iso()
            self._auto_task = asyncio.create_task(self._auto_reply_loop())
        except Exception as exc:  # noqa: BLE001
            self._auto_last_error = f"自动回复任务恢复失败：{exc}"
            self._auto_config["enabled"] = False
            self._persist_auto_config(self._auto_config, enabled=False)
        return self.get_auto_reply_status()

    def get_auto_reply_status(self) -> Dict[str, Any]:
        running = bool(self._auto_task and not self._auto_task.done())
        return {
            "running": running,
            "supports_auto_delete_gate": True,
            "config": self._auto_config if running else self._auto_config,
            "last_result": self._auto_last_result,
            "last_error": self._auto_last_error,
            "ai_job_stats": self.get_ai_reply_job_stats(
                account_id=self._auto_config.get("account_id") if self._auto_config else None,
            ),
        }

    def get_ai_reply_job_stats(self, *, account_id: Optional[str] = None) -> Dict[str, int]:
        """Return the current first-level AI queue state for the selected account scope."""
        now_text = now_beijing_iso()
        conditions = [
            "items.comment_level = 1",
            "items.is_author_comment = 0",
        ]
        values: List[Any] = []
        if account_id and not self._is_all_accounts_target(account_id):
            conditions.append("items.account_id = ?")
            values.append(str(account_id).strip())

        where_sql = " AND ".join(conditions)
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT
                    SUM(CASE WHEN jobs.status = 'pending'
                              AND (jobs.next_attempt_at IS NULL OR jobs.next_attempt_at <= ?) THEN 1 ELSE 0 END) AS pending_count,
                    SUM(CASE WHEN jobs.status = 'pending'
                              AND jobs.next_attempt_at > ? THEN 1 ELSE 0 END) AS retry_waiting_count,
                    SUM(CASE WHEN jobs.status = 'sending' THEN 1 ELSE 0 END) AS sending_count,
                    SUM(CASE WHEN jobs.status = 'failed' THEN 1 ELSE 0 END) AS failed_count,
                    SUM(CASE WHEN jobs.status = 'sent' THEN 1 ELSE 0 END) AS sent_count,
                    SUM(CASE WHEN items.ai_status = 'manual_review' THEN 1 ELSE 0 END) AS manual_review_count,
                    SUM(CASE WHEN items.ai_status = 'profile_required' THEN 1 ELSE 0 END) AS profile_required_count
                FROM comment_items AS items
                LEFT JOIN comment_ai_reply_jobs AS jobs ON jobs.comment_db_id = items.id
                WHERE {where_sql}
                """,
                [now_text, now_text, *values],
            ).fetchone()

        return {
            "pending_count": int(row["pending_count"] or 0),
            "retry_waiting_count": int(row["retry_waiting_count"] or 0),
            "sending_count": int(row["sending_count"] or 0),
            "failed_count": int(row["failed_count"] or 0),
            "sent_count": int(row["sent_count"] or 0),
            "manual_review_count": int(row["manual_review_count"] or 0),
            "profile_required_count": int(row["profile_required_count"] or 0),
        }

    async def _auto_reply_loop(self) -> None:
        while True:
            try:
                config = dict(self._auto_config)
                self._auto_last_result = await self.sync_douyin_comments(
                    account_id=config["account_id"],
                    video_id=config.get("video_id"),
                    limit=config.get("limit", 20),
                    auto_reply=not bool(config.get("ai_reply")),
                    ai_reply=bool(config.get("ai_reply")),
                    auto_delete=config.get("auto_delete") is True,
                )
                if config.get("ai_reply"):
                    self._auto_last_result["ai_job_result"] = await self.process_ai_reply_jobs(
                        account_id=config["account_id"],
                        limit=config.get("limit", 20),
                    )
                    self._auto_last_result["ai_job_stats"] = self.get_ai_reply_job_stats(
                        account_id=config["account_id"],
                    )
                self._auto_last_error = self._auto_last_result.get("error_summary")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._auto_last_error = str(exc)
                logger.warning(f"[CommentReply] auto worker failed: {exc}")
            await asyncio.sleep(int(self._auto_config.get("interval_seconds") or 300))

    async def reply_to_comment(
        self,
        comment_db_id: int,
        *,
        reply_text: str,
        send: bool = True,
        ai_job: bool = False,
    ) -> Dict[str, Any]:
        reply_text = (reply_text or "").strip()
        if not reply_text:
            raise ValueError("reply_text cannot be empty")
        async with self._operation_lock(f"reply:{int(comment_db_id)}"):
            return await self._reply_to_comment_locked(
                comment_db_id,
                reply_text=reply_text,
                send=send,
                ai_job=ai_job,
            )

    async def _reply_to_comment_locked(
        self,
        comment_db_id: int,
        *,
        reply_text: str,
        send: bool,
        ai_job: bool = False,
    ) -> Dict[str, Any]:
        comment = self.get_comment(comment_db_id)
        if comment["platform"] != "douyin":
            raise ValueError("only douyin comments are supported in this version")
        if int(comment.get("comment_level") or 1) != 1:
            raise ValueError("仅支持回复作品下的一级评论")

        if not send:
            return self._mark_reply_pending(comment_db_id, reply_text)

        prior_replied = self._find_prior_replied_comment(comment)
        if comment.get("status") == "replied" or prior_replied:
            prior = prior_replied or comment
            if comment.get("status") != "replied":
                self._mark_replied(
                    comment_db_id,
                    (prior.get("reply_text") or reply_text or "").strip(),
                    {"provider": "local", "already_replied": True},
                )
                comment = self.get_comment(comment_db_id)
            return {
                "sent": True,
                "comment": comment,
                "platform_response": {
                    "provider": "local",
                    "already_replied": True,
                    "message": "comment already replied before",
                },
            }

        if ai_job:
            self._validate_ai_send_execution_gate(comment)

        try:
            account = self._find_account_for_comment(comment, "douyin")
            effective_comment = dict(comment)
            effective_comment["account_id"] = str(account.get("account_id") or "").strip()
            effective_comment["account_unique_id"] = str(account.get("user_id") or "").strip() or None
            response = await self._send_douyin_reply(effective_comment, reply_text)
            sent = self._is_douyin_reply_success(response)
            if sent:
                self._mark_replied(comment_db_id, reply_text, response)
            else:
                self._mark_reply_failed(comment_db_id, reply_text, response)
            return {
                "sent": sent,
                "comment": self.get_comment(comment_db_id),
                "platform_response": response,
            }
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
            self._mark_reply_failed(comment_db_id, reply_text, {"error": error})
            raise

    async def delete_comment(self, comment_db_id: int) -> Dict[str, Any]:
        async with self._operation_lock(f"delete:{int(comment_db_id)}"):
            return await self._delete_comment_locked(comment_db_id)

    async def _delete_comment_locked(self, comment_db_id: int) -> Dict[str, Any]:
        comment = self.get_comment(comment_db_id)
        if comment["platform"] != "douyin":
            raise ValueError("only douyin comments are supported in this version")
        if comment.get("status") == "deleted":
            return {
                "deleted": True,
                "comment": comment,
                "platform_response": {
                    "provider": "local",
                    "already_deleted": True,
                    "message": "comment already marked deleted",
                },
            }

        try:
            account = self._find_account_for_comment(comment, "douyin")
            effective_comment = dict(comment)
            effective_comment["account_id"] = str(account.get("account_id") or "").strip()
            effective_comment["account_unique_id"] = str(account.get("user_id") or "").strip() or None
            response = await self._delete_douyin_comment(effective_comment)
            deleted = self._is_douyin_delete_success(response)
            if deleted:
                self._mark_deleted(comment_db_id, response)
            else:
                self._mark_delete_failed(comment_db_id, response)
            return {
                "deleted": deleted,
                "comment": self.get_comment(comment_db_id),
                "platform_response": response,
            }
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
            self._mark_delete_failed(comment_db_id, {"error": error})
            raise

    def get_comment(self, comment_db_id: int) -> Dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM comment_items WHERE id = ?", (comment_db_id,)).fetchone()
        if not row:
            raise ValueError("comment not found")
        return self._format_comment(dict(row))

    def _normalize_platform(self, platform: str) -> str:
        normalized = (platform or "").strip().lower()
        if normalized not in SUPPORTED_PLATFORMS:
            raise ValueError(f"unsupported platform: {platform}")
        return normalized

    @staticmethod
    def _normalize_rule_account_id(account_id: Any) -> Optional[str]:
        normalized = str(account_id or "").strip()
        if not normalized or normalized.lower() in {"all", "global", "*"}:
            return None
        return normalized

    def _format_rule(self, row: Dict[str, Any]) -> Dict[str, Any]:
        keywords = row.get("keywords") or "[]"
        try:
            parsed_keywords = json.loads(keywords) if isinstance(keywords, str) else keywords
        except Exception:
            parsed_keywords = []
        row["keywords"] = parsed_keywords if isinstance(parsed_keywords, list) else []
        row["enabled"] = bool(row.get("enabled"))
        row["auto_reply"] = bool(row.get("auto_reply"))
        row["account_id"] = self._normalize_rule_account_id(row.get("account_id"))
        row["scope"] = "account" if row["account_id"] else "global"
        row["reply_strategy"] = row.get("reply_strategy") or "random"
        row["next_reply_index"] = self._safe_int(row.get("next_reply_index"))
        return row

    def _format_delete_rule(self, row: Dict[str, Any]) -> Dict[str, Any]:
        keywords = row.get("keywords") or "[]"
        try:
            parsed_keywords = json.loads(keywords) if isinstance(keywords, str) else keywords
        except Exception:
            parsed_keywords = []
        row["keywords"] = parsed_keywords if isinstance(parsed_keywords, list) else []
        row["enabled"] = bool(row.get("enabled"))
        row["auto_delete"] = bool(row.get("auto_delete"))
        row["account_id"] = self._normalize_rule_account_id(row.get("account_id"))
        row["scope"] = "account" if row["account_id"] else "global"
        return row

    def _format_comment(self, row: Dict[str, Any], *, include_raw: bool = False) -> Dict[str, Any]:
        raw_data = row.get("raw_data")
        if include_raw:
            try:
                row["raw_data"] = json.loads(raw_data) if isinstance(raw_data, str) and raw_data else raw_data
            except Exception:
                row["raw_data"] = raw_data
        else:
            row.pop("raw_data", None)
        row["comment_level"] = max(1, self._safe_int(row.get("comment_level")))
        row["is_author_comment"] = bool(row.get("is_author_comment"))
        for key in ("ai_risk_flags", "ai_facts_used"):
            value = row.get(key)
            if isinstance(value, str) and value:
                try:
                    row[key] = json.loads(value)
                except Exception:
                    row[key] = []
            elif not isinstance(value, list):
                row[key] = []
        row["ai_confidence"] = (
            float(row["ai_confidence"])
            if row.get("ai_confidence") is not None
            else None
        )
        return row

    def _find_account(self, account_id: str, platform: str) -> Dict[str, Any]:
        account = cookie_manager.get_account_by_id(account_id)
        if not account:
            raise ValueError("account not found")
        account_platform = (account.get("platform") or "").strip().lower()
        if account_platform != platform:
            raise ValueError(f"account platform is {account_platform}, expected {platform}")
        return account

    def _find_account_for_comment(self, comment: Dict[str, Any], platform: str) -> Dict[str, Any]:
        # The row's account_id can be historical after a cookie rebind. Prefer
        # immutable platform identities so analysis and sending use the current
        # account whenever the platform can resolve it.
        for key in ("account_unique_id", "account_uid", "account_sec_uid"):
            value = str(comment.get(key) or "").strip()
            if not value:
                continue
            account = cookie_manager.get_account_by_user_id(value, platform=platform)
            if account:
                return account

        account_id = str(comment.get("account_id") or "").strip()
        if account_id:
            account = cookie_manager.get_account_by_id(account_id)
            if account and str(account.get("platform") or "").strip().lower() == platform:
                return account
        raise ValueError("评论所属账号不存在或已重新绑定且缺少平台身份标识")

    def _operation_lock(self, key: str) -> asyncio.Lock:
        lock = self._operation_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._operation_locks[key] = lock
        return lock

    def _list_platform_accounts(self, platform: str) -> List[Dict[str, Any]]:
        platform = self._normalize_platform(platform)
        accounts: List[Dict[str, Any]] = []
        for item in cookie_manager.list_flat_accounts():
            account_id = str(item.get("account_id") or item.get("id") or "").strip()
            if not account_id:
                continue
            account_platform = str(item.get("platform") or "").strip().lower()
            if account_platform != platform:
                continue
            try:
                accounts.append(self._find_account(account_id, platform))
            except Exception as exc:
                logger.warning(f"[CommentReply] skip unavailable {platform} account {account_id}: {exc}")
        return accounts

    def _is_all_accounts_target(self, account_id: Optional[str]) -> bool:
        return not str(account_id or "").strip() or str(account_id).strip().lower() in {"all", "*", "__all__"}

    def _cookie_header_for_account(self, account: Dict[str, Any]) -> str:
        cookie_data = account.get("cookie") or cookie_manager._read_cookie_file(account.get("cookie_file") or "")
        return self._build_cookie_header(cookie_data, domain_filter="douyin.com") or self._build_cookie_header(cookie_data)

    def _build_cookie_header(self, cookie_data: Any, domain_filter: Optional[str] = None) -> str:
        cookies: List[Dict[str, Any]] = []
        if isinstance(cookie_data, dict):
            if isinstance(cookie_data.get("cookies"), list):
                cookies.extend(cookie_data["cookies"])
            if isinstance(cookie_data.get("origins"), list):
                for origin in cookie_data["origins"]:
                    if isinstance(origin, dict):
                        cookies.extend(origin.get("cookies") or [])
        elif isinstance(cookie_data, list):
            cookies.extend([item for item in cookie_data if isinstance(item, dict)])

        pairs: List[str] = []
        for cookie in cookies:
            name = cookie.get("name")
            value = cookie.get("value")
            if not name or value is None:
                continue
            if domain_filter:
                domain = cookie.get("domain") or ""
                if domain_filter not in domain:
                    continue
            pairs.append(f"{name}={value}")
        return "; ".join(pairs)

    def _target_videos(
        self,
        *,
        account_id: str,
        platform: str,
        video_id: Optional[str],
        limit: int,
    ) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            if video_id:
                rows = conn.execute(
                    """
                    SELECT video_id, title, publish_date
                    FROM video_analytics
                    WHERE platform = ? AND account_id = ? AND video_id = ?
                    LIMIT 1
                    """,
                    (platform, account_id, video_id),
                ).fetchall()
                if not rows:
                    rows = [{"video_id": video_id, "title": "", "publish_date": ""}]
            else:
                rows = conn.execute(
                    """
                    SELECT video_id, title, publish_date
                    FROM video_analytics
                    WHERE platform = ?
                      AND account_id = ?
                      AND video_id IS NOT NULL
                      AND video_id != ''
                      AND video_id NOT LIKE 'dy_dom_%'
                    ORDER BY COALESCE(publish_date, collected_at, last_updated) DESC
                    LIMIT ?
                    """,
                    (platform, account_id, max(1, min(int(limit), 50))),
                ).fetchall()
        return [dict(row) for row in rows]

    async def _build_douyin_crawler(self, cookie_header: str) -> Any:
        douyin_root = Path(settings.BASE_DIR) / "douyin_tiktok_api"
        if str(douyin_root) not in sys.path:
            sys.path.insert(0, str(douyin_root))
        from crawlers.douyin.web import web_crawler as web_crawler_module  # type: ignore
        from crawlers.douyin.web.web_crawler import DouyinWebCrawler  # type: ignore

        try:
            web_crawler_module.config["TokenManager"]["douyin"]["headers"]["Cookie"] = cookie_header
        except Exception:
            pass
        return DouyinWebCrawler()

    def _extract_douyin_comments(self, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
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

    def _extract_embedded_douyin_replies(self, comment: Dict[str, Any]) -> List[Dict[str, Any]]:
        replies = comment.get("reply_comment")
        if not isinstance(replies, list):
            return []
        return [item for item in replies if isinstance(item, dict)]

    async def _fetch_douyin_comment_replies(
        self,
        crawler: Any,
        *,
        video_id: str,
        parent_comment: Dict[str, Any],
        count: int = 20,
        max_pages: int = 50,
    ) -> List[Dict[str, Any]]:
        parent_comment_id = str(
            parent_comment.get("cid")
            or parent_comment.get("comment_id")
            or parent_comment.get("id")
            or ""
        ).strip()
        if not parent_comment_id:
            return []

        embedded = self._extract_embedded_douyin_replies(parent_comment)
        replies: List[Dict[str, Any]] = []
        seen_ids: set[str] = set()

        def append_unique(items: List[Dict[str, Any]]) -> None:
            for item in items:
                comment_id = str(
                    item.get("cid") or item.get("comment_id") or item.get("id") or ""
                ).strip()
                if not comment_id or comment_id in seen_ids:
                    continue
                seen_ids.add(comment_id)
                replies.append(item)

        append_unique(embedded)
        reply_total = self._safe_int(
            parent_comment.get("reply_comment_total")
            or parent_comment.get("comment_reply_total")
        )
        if reply_total <= len(replies):
            return replies

        cursor = 0
        page_size = max(1, min(int(count or 20), 20))
        for _ in range(max(1, int(max_pages))):
            payload = await crawler.fetch_video_comments_reply(
                item_id=str(video_id),
                comment_id=parent_comment_id,
                cursor=cursor,
                count=page_size,
            )
            if not isinstance(payload, dict):
                raise RuntimeError("secondary comment endpoint returned invalid payload")
            status_code = payload.get("status_code")
            if status_code is not None and str(status_code) != "0":
                raise RuntimeError(
                    f"secondary comment endpoint failed with status_code={status_code}"
                )
            append_unique(self._extract_douyin_comments(payload))
            if reply_total > 0 and len(replies) >= reply_total:
                break
            has_more = payload.get("has_more") in (1, "1", True)
            next_cursor = self._safe_int(payload.get("cursor"))
            if not has_more or next_cursor <= cursor:
                break
            cursor = next_cursor
        return replies

    def _normalize_douyin_comment(
        self,
        account: Dict[str, Any],
        video: Dict[str, Any],
        comment: Dict[str, Any],
        *,
        parent_comment_id: Optional[str] = None,
        comment_level: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        comment_id = comment.get("cid") or comment.get("comment_id") or comment.get("id")
        text = comment.get("text") or comment.get("content") or ""
        if not comment_id or not str(text).strip():
            return None

        user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
        raw_parent_comment_id = str(
            parent_comment_id
            or comment.get("reply_id")
            or comment.get("parent_id")
            or ""
        ).strip()
        normalized_parent_comment_id = "" if raw_parent_comment_id == "0" else raw_parent_comment_id
        raw_reply_to_reply_id = str(comment.get("reply_to_reply_id") or "").strip()
        normalized_reply_to_reply_id = "" if raw_reply_to_reply_id == "0" else raw_reply_to_reply_id
        normalized_level = self._safe_int(comment_level or comment.get("level"))
        if normalized_level <= 0:
            normalized_level = 2 if normalized_parent_comment_id else 1
        is_author_comment = self._is_douyin_author_comment(account, comment, user)
        return {
            "platform": "douyin",
            "account_id": account.get("account_id") or "",
            "account_uid": str(account.get("uid") or account.get("douyin_uid") or "").strip() or None,
            "account_sec_uid": str(account.get("sec_uid") or account.get("douyin_sec_uid") or "").strip() or None,
            "account_unique_id": str(account.get("user_id") or "").strip() or None,
            "account_name": account.get("name") or account.get("original_name") or "",
            "video_id": str(video.get("video_id") or ""),
            "video_title": video.get("title") or "",
            "comment_id": str(comment_id),
            "parent_comment_id": normalized_parent_comment_id,
            "reply_to_reply_id": normalized_reply_to_reply_id,
            "comment_level": normalized_level,
            "is_author_comment": is_author_comment,
            "commenter_id": str(user.get("uid") or user.get("sec_uid") or ""),
            "commenter_name": user.get("nickname") or user.get("unique_id") or "",
            "comment_text": str(text).strip(),
            "like_count": self._safe_int(comment.get("digg_count") or comment.get("like_count")),
            "comment_time": self._format_comment_time(comment.get("create_time")),
            "collected_at": now_beijing_iso(),
            "status": "new",
            "matched_rule_id": None,
            "suggested_reply": None,
            "raw_data": json.dumps(comment, ensure_ascii=False),
        }

    def _is_douyin_author_comment(
        self,
        account: Dict[str, Any],
        comment: Dict[str, Any],
        user: Dict[str, Any],
    ) -> bool:
        if self._safe_int(comment.get("label_type")) == 1:
            return True
        if str(comment.get("label_text") or "").strip() == "作者":
            return True
        account_identity = {
            str(value).strip()
            for value in (
                account.get("uid"),
                account.get("douyin_uid"),
                account.get("sec_uid"),
                account.get("douyin_sec_uid"),
                account.get("user_id"),
            )
            if str(value or "").strip()
        }
        user_identity = {
            str(value).strip()
            for value in (user.get("uid"), user.get("sec_uid"), user.get("unique_id"))
            if str(value or "").strip()
        }
        return bool(account_identity.intersection(user_identity))

    def _format_comment_time(self, value: Any) -> str:
        if value is None or value == "":
            return ""
        try:
            timestamp = int(value)
            if timestamp > 100000000000:
                timestamp = timestamp // 1000
            from datetime import datetime, timezone, timedelta

            return datetime.fromtimestamp(timestamp, timezone(timedelta(hours=8))).isoformat()
        except Exception:
            return str(value)

    def _upsert_comment(self, comment: Dict[str, Any]) -> Dict[str, Any]:
        with self._connect() as conn:
            prior_row = conn.execute(
                """
                SELECT *
                FROM comment_items
                WHERE platform = ?
                  AND account_id = ?
                  AND video_id = ?
                  AND comment_id = ?
                  AND (
                    status IN ('replied', 'deleted')
                    OR COALESCE(replied_at, '') != ''
                  )
                ORDER BY
                  CASE status WHEN 'deleted' THEN 0 WHEN 'replied' THEN 1 ELSE 2 END,
                  COALESCE(deleted_at, replied_at, collected_at) DESC,
                  id DESC
                LIMIT 1
                """,
                (comment["platform"], comment["account_id"], comment["video_id"], comment["comment_id"]),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO comment_items (
                    platform, account_id, account_uid, account_sec_uid, account_unique_id, account_name, video_id, video_title,
                    comment_id, parent_comment_id, reply_to_reply_id, comment_level, is_author_comment,
                    commenter_id, commenter_name,
                    comment_text, like_count, comment_time, collected_at, status,
                    matched_rule_id, matched_delete_rule_id, suggested_reply, raw_data
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(platform, account_id, video_id, comment_id) DO UPDATE SET
                    account_uid = COALESCE(excluded.account_uid, comment_items.account_uid),
                    account_sec_uid = COALESCE(excluded.account_sec_uid, comment_items.account_sec_uid),
                    account_unique_id = COALESCE(excluded.account_unique_id, comment_items.account_unique_id),
                    account_name = excluded.account_name,
                    video_title = excluded.video_title,
                    parent_comment_id = excluded.parent_comment_id,
                    reply_to_reply_id = excluded.reply_to_reply_id,
                    comment_level = excluded.comment_level,
                    is_author_comment = excluded.is_author_comment,
                    commenter_id = excluded.commenter_id,
                    commenter_name = excluded.commenter_name,
                    comment_text = excluded.comment_text,
                    like_count = excluded.like_count,
                    comment_time = excluded.comment_time,
                    collected_at = excluded.collected_at,
                    status = CASE
                        WHEN comment_items.status = 'replied' THEN comment_items.status
                        WHEN comment_items.status = 'deleted' THEN comment_items.status
                        WHEN COALESCE(comment_items.replied_at, '') != '' THEN 'replied'
                        ELSE excluded.status
                    END,
                    matched_rule_id = excluded.matched_rule_id,
                    matched_delete_rule_id = excluded.matched_delete_rule_id,
                    suggested_reply = excluded.suggested_reply,
                    raw_data = excluded.raw_data
                """,
                (
                    comment["platform"],
                    comment["account_id"],
                    comment.get("account_uid"),
                    comment.get("account_sec_uid"),
                    comment.get("account_unique_id"),
                    comment["account_name"],
                    comment["video_id"],
                    comment["video_title"],
                    comment["comment_id"],
                    comment["parent_comment_id"],
                    comment.get("reply_to_reply_id"),
                    self._safe_int(comment.get("comment_level")) or 1,
                    1 if comment.get("is_author_comment") else 0,
                    comment["commenter_id"],
                    comment["commenter_name"],
                    comment["comment_text"],
                    comment["like_count"],
                    comment["comment_time"],
                    comment["collected_at"],
                    comment.get("status") or "new",
                    comment.get("matched_rule_id"),
                    comment.get("matched_delete_rule_id"),
                    comment.get("suggested_reply"),
                    comment.get("raw_data"),
                ),
            )
            conn.commit()
            row = conn.execute(
                """
                SELECT * FROM comment_items
                WHERE platform = ? AND account_id = ? AND video_id = ? AND comment_id = ?
                """,
                (comment["platform"], comment["account_id"], comment["video_id"], comment["comment_id"]),
            ).fetchone()
            if prior_row and row and prior_row["id"] != row["id"]:
                prior_status = prior_row["status"]
                if prior_status == "replied" or prior_row["replied_at"]:
                    conn.execute(
                        """
                        UPDATE comment_items
                        SET status = 'replied',
                            reply_text = COALESCE(NULLIF(reply_text, ''), ?),
                            replied_at = COALESCE(replied_at, ?),
                            reply_error = NULL
                        WHERE id = ? AND status != 'deleted'
                        """,
                        (prior_row["reply_text"] or "", prior_row["replied_at"] or now_beijing_iso(), row["id"]),
                    )
                elif prior_status == "deleted":
                    conn.execute(
                        """
                        UPDATE comment_items
                        SET status = 'deleted',
                            deleted_at = COALESCE(deleted_at, ?),
                            delete_error = NULL,
                            reply_error = NULL
                        WHERE id = ?
                        """,
                        (prior_row["deleted_at"] or now_beijing_iso(), row["id"]),
                    )
                conn.commit()
                row = conn.execute("SELECT * FROM comment_items WHERE id = ?", (row["id"],)).fetchone()
        return self._format_comment(dict(row))

    def _find_prior_replied_comment(self, comment: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM comment_items
                WHERE platform = ?
                  AND account_id = ?
                  AND video_id = ?
                  AND comment_id = ?
                  AND (
                    status = 'replied'
                    OR COALESCE(replied_at, '') != ''
                  )
                ORDER BY COALESCE(replied_at, collected_at) DESC, id DESC
                LIMIT 1
                """,
                (comment.get("platform"), comment.get("account_id"), comment.get("video_id"), comment.get("comment_id")),
            ).fetchone()
        return self._format_comment(dict(row)) if row else None

    def _match_rule(
        self,
        platform: str,
        text: str,
        *,
        account_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        text = text or ""
        normalized_account_id = self._normalize_rule_account_id(account_id)
        rules = [
            rule
            for rule in self.list_rules(platform)
            if self._rule_applies_to_account(rule, normalized_account_id)
        ]
        rules.sort(key=self._rule_match_order)
        for rule in rules:
            if not rule.get("enabled"):
                continue
            keywords = rule.get("keywords") or []
            mode = rule.get("match_mode") or "any"
            if mode == "regex":
                matched = any(re.search(pattern, text, re.IGNORECASE) for pattern in keywords)
            elif mode == "all":
                matched = all(keyword.lower() in text.lower() for keyword in keywords)
            else:
                matched = any(keyword.lower() in text.lower() for keyword in keywords)
            if matched:
                return rule
        return None

    def _match_delete_rule(
        self,
        platform: str,
        text: str,
        *,
        account_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        text = text or ""
        normalized_account_id = self._normalize_rule_account_id(account_id)
        rules = [
            rule
            for rule in self.list_delete_rules(platform)
            if self._rule_applies_to_account(rule, normalized_account_id)
        ]
        rules.sort(key=self._rule_match_order)
        for rule in rules:
            if not rule.get("enabled"):
                continue
            keywords = rule.get("keywords") or []
            mode = rule.get("match_mode") or "any"
            if mode == "regex":
                matched = any(re.search(pattern, text, re.IGNORECASE) for pattern in keywords)
            elif mode == "all":
                matched = all(keyword.lower() in text.lower() for keyword in keywords)
            else:
                matched = any(keyword.lower() in text.lower() for keyword in keywords)
            if matched:
                return rule
        return None

    def _rule_applies_to_account(
        self,
        rule: Dict[str, Any],
        account_id: Optional[str],
    ) -> bool:
        rule_account_id = self._normalize_rule_account_id(rule.get("account_id"))
        return rule_account_id is None or rule_account_id == account_id

    def _rule_match_order(self, rule: Dict[str, Any]) -> tuple[int, int, int]:
        return (
            self._safe_int(rule.get("priority")),
            0 if self._normalize_rule_account_id(rule.get("account_id")) else 1,
            self._safe_int(rule.get("id")),
        )

    def _render_reply(self, rule: Dict[str, Any], comment: Dict[str, Any]) -> str:
        template = self._pick_reply_template(rule)
        values = {
            "nickname": comment.get("commenter_name") or "朋友",
            "comment": comment.get("comment_text") or "",
            "video_title": comment.get("video_title") or "",
            "account_name": comment.get("account_name") or "",
        }
        try:
            return template.format(**values)
        except Exception:
            return template

    def _pick_reply_template(self, rule: Dict[str, Any]) -> str:
        templates = [
            item.strip()
            for item in re.split(r"[\r\n]+", str(rule.get("reply_template") or ""))
            if item.strip()
        ]
        if not templates:
            return str(rule.get("reply_template") or "")
        if len(templates) == 1:
            return templates[0]
        if (rule.get("reply_strategy") or "random") == "sequence":
            index = self._safe_int(rule.get("next_reply_index")) % len(templates)
            self._advance_rule_reply_index(int(rule["id"]), index + 1)
            return templates[index]
        last_index = self._safe_int(rule.get("next_reply_index")) - 1
        candidate_indexes = [index for index in range(len(templates)) if index != last_index]
        if not candidate_indexes:
            candidate_indexes = list(range(len(templates)))
        index = random.choice(candidate_indexes)
        self._advance_rule_reply_index(int(rule["id"]), index + 1)
        return templates[index]

    def _advance_rule_reply_index(self, rule_id: int, next_index: int) -> None:
        try:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE auto_reply_rules SET next_reply_index = ?, updated_at = ? WHERE id = ?",
                    (int(next_index), now_beijing_iso(), rule_id),
                )
                conn.commit()
        except Exception as exc:
            logger.warning(f"[CommentReply] failed to advance reply index: {exc}")

    async def _send_douyin_reply(self, comment: Dict[str, Any], reply_text: str) -> Dict[str, Any]:
        account = self._find_account(comment["account_id"], "douyin")
        normal_page_response = await self._send_douyin_normal_page_reply(
            comment,
            reply_text,
            account,
        )
        if normal_page_response.get("send_attempted") or self._is_douyin_reply_success(normal_page_response):
            return normal_page_response

        creator_response = await self._send_douyin_creator_ui_reply(comment, reply_text, account)
        if self._is_douyin_reply_success(creator_response):
            return creator_response

        if creator_response.get("error_code") == "creator_navigation_failed":
            return {
                **creator_response,
                "error": (
                    "抖音创作者后台无法打开，已停止发送。请检查该账号绑定代理的 DNS/出口连通性，"
                    "以及账号 Cookie 是否仍有效；本次未继续调用旧网页接口。"
                ),
            }

        await self._ensure_douyin_oauth_token(comment["account_id"])
        openapi_config = self._douyin_openapi_config(account)
        if openapi_config["available"]:
            return await self._send_douyin_openapi_reply(comment, reply_text, openapi_config)

        response = await self._send_douyin_web_reply(comment, reply_text, account)
        if response.get("http_status") != 200:
            missing = "、".join(
                {
                    "access_token": "访问令牌",
                    "open_id": "账号授权 ID",
                }.get(item, item)
                for item in openapi_config["missing"]
            )
            creator_error = self._format_user_facing_browser_error(creator_response.get("error") or "")
            response["official_api_missing"] = openapi_config["missing"]
            response["creator_ui_response"] = creator_response
            response["error"] = (
                f"抖音创作者后台浏览器回复失败：{creator_error or '页面未完成回复'}；"
                f"官方评论接口未配置 {missing}，已尝试旧网页接口但被抖音返回 "
                f"HTTP {response.get('http_status')}。请给该账号配置抖音开放平台评论管理权限后再发送。"
            )
        return response

    async def _send_douyin_normal_page_reply(
        self,
        comment: Dict[str, Any],
        reply_text: str,
        account: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Reply through the logged-in www.douyin.com comment panel.

        The keyword worker already calls ``reply_to_comment``.  Keeping this
        normal-page path inside that sender makes keyword replies use the same
        visible comment controls as a user, while leaving the creator-center
        and official API fallbacks available for accounts that cannot render
        the public video page.
        """
        from utils.playwright_provider import async_playwright

        video_id = str(comment.get("video_id") or "").strip()
        if not video_id:
            return {
                "provider": "douyin_web_ui",
                "reply_method": "normal_page_dom",
                "http_status": 0,
                "error": "missing video_id",
            }

        storage_state = account.get("cookie") or cookie_manager._read_cookie_file(
            account.get("cookie_file") or ""
        )
        if not storage_state:
            return {
                "provider": "douyin_web_ui",
                "reply_method": "normal_page_dom",
                "http_status": 0,
                "error": "account storage_state is missing",
            }

        playwright = await async_playwright().start()
        browser = context = None
        send_attempted = False
        try:
            browser, context = await self._create_douyin_account_context(
                playwright, account=account, storage_state=storage_state,
            )
            page = await context.new_page()
            await page.goto(f"https://www.douyin.com/video/{video_id}", wait_until="domcontentloaded")
            tab = page.get_by_text(re.compile(r"^评论\s*[（(]\d+")).first
            if await tab.count() or await page.locator('[data-e2e="comment-item"]:visible').count() == 0:
                try:
                    await tab.click(timeout=8000)
                except Exception:
                    from fastapi_app.api.v1.account_warmup.router import _open_comment_panel

                    if not await _open_comment_panel(page):
                        raise ValueError("作品评论面板未打开")

            nickname = str(comment.get("commenter_name") or "").strip()
            original = str(comment.get("comment_text") or "").strip()
            if not nickname or not original:
                raise ValueError("缺少目标评论的昵称或正文")
            rows = page.locator('[data-e2e="comment-item"]:visible')
            target = rows.filter(has=page.get_by_text(nickname, exact=True)).filter(
                has=page.get_by_text(original, exact=True)
            )
            await target.first.wait_for(state="visible", timeout=6000)
            if await target.count() != 1:
                raise ValueError("存在多条相同评论，无法唯一定位")
            await target.get_by_text("回复", exact=True).click(timeout=5000)
            await target.get_by_text("回复中", exact=True).wait_for(timeout=4000)
            editor = page.locator('[contenteditable="true"]:visible')
            await editor.fill(reply_text)
            await target.get_by_text("回复中", exact=True).wait_for(timeout=2000)
            async with page.expect_response(
                lambda r: r.request.method == "POST" and "/comment/publish" in r.url,
                timeout=15000,
            ) as receipt:
                send_attempted = True
                await editor.press("Enter")
            response = await receipt.value
            data = await response.json()
            posted = data.get("comment") or {}
            if (response.status != 200 or data.get("status_code") != 0
                    or str(posted.get("reply_id")) != str(comment["comment_id"])
                    or posted.get("text") != reply_text or not posted.get("cid")):
                raise ValueError("平台回执未确认目标评论及回复正文")
            return {
                "provider": "douyin_web_ui", "reply_method": "normal_page_dom",
                "http_status": response.status, "status_code": 0, "verified": True,
                "reply_id": str(posted["cid"]), "parent_id": str(posted["reply_id"]),
            }
        except Exception as exc:
            dom_error = str(exc)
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
            try:
                await playwright.stop()
            except Exception:
                pass

        return {
            "provider": "douyin_web_ui",
            "reply_method": "normal_page_dom",
            "http_status": 0,
            "verified": False,
            "send_attempted": send_attempted,
            "error": dom_error or "normal page DOM reply failed",
        }

    async def _delete_douyin_comment(self, comment: Dict[str, Any]) -> Dict[str, Any]:
        account = self._find_account(comment["account_id"], "douyin")
        try:
            return await self._delete_douyin_creator_browser_api_comment(comment, account)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[CommentReply] Douyin creator delete failed: {exc}")
            return {
                "provider": "douyin_creator_ui",
                "delete_method": "creator_browser_api",
                "http_status": 0,
                "error": str(exc),
            }

    async def _delete_douyin_creator_browser_api_comment(
        self,
        comment: Dict[str, Any],
        account: Dict[str, Any],
    ) -> Dict[str, Any]:
        from utils.playwright_provider import async_playwright

        storage_state = account.get("cookie") or cookie_manager._read_cookie_file(account.get("cookie_file") or "")
        if not storage_state:
            raise ValueError("account storage_state is missing")

        playwright = await async_playwright().start()
        browser = None
        context = None
        try:
            browser, context = await self._create_douyin_account_context(
                playwright,
                account=account,
                storage_state=storage_state,
            )
            page = await context.new_page()
            try:
                await self._open_douyin_creator_comment_page(page)
                await page.wait_for_timeout(12000)
                return await self._send_douyin_creator_browser_api_delete(page, comment)
            finally:
                try:
                    if account.get("cookie_file"):
                        await context.storage_state(path=str(Path(settings.COOKIE_FILES_DIR) / account["cookie_file"]))
                except Exception:
                    pass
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
            try:
                await playwright.stop()
            except Exception:
                pass

    async def _send_douyin_creator_browser_api_delete(
        self,
        page: Any,
        comment: Dict[str, Any],
    ) -> Dict[str, Any]:
        video_id = str(comment.get("video_id") or "").strip()
        comment_id = await self._resolve_douyin_creator_comment_id(page, comment)
        if not video_id or not comment_id:
            return {
                "provider": "douyin_creator_ui",
                "delete_method": "creator_browser_api",
                "http_status": 0,
                "error": "missing video_id or comment_id",
            }

        result = await page.evaluate(
            """
            async ({ awemeId, commentId }) => {
                const payload = { cids: String(commentId), need_block: false };
                const candidates = [
                    `/aweme/janus/creator/comment/aweme/v1/web/comment/multi_delete/` +
                        `?cids=${encodeURIComponent(commentId)}` +
                        `&need_block=false&aid=2906&device_platform=webapp`,
                    `/aweme/janus/creator/comment/aweme/v1/web/comment/multi_delete/` +
                        `?aweme_id=${encodeURIComponent(awemeId)}` +
                        `&cids=${encodeURIComponent(commentId)}` +
                        `&need_block=false&channel_id=618&aid=2906&device_platform=webapp`,
                ];
                const attempts = [];
                for (const url of candidates) {
                    const resp = await fetch(url, {
                        method: "POST",
                        credentials: "include",
                        headers: {
                            "accept": "application/json, text/plain, */*",
                            "content-type": "application/json",
                        },
                        body: JSON.stringify(payload),
                    });
                    const bodyText = await resp.text();
                    let body = null;
                    try {
                        body = bodyText ? JSON.parse(bodyText) : {};
                    } catch {
                        body = { raw: bodyText.slice(0, 1000) };
                    }
                    const attempt = { url, http_status: resp.status, body };
                    attempts.push(attempt);
                    if (
                        resp.status === 200 &&
                        body &&
                        (body.status_code === 0 || body.error_code === 0 || body.code === 0)
                    ) {
                        return { attempts, selected: attempt };
                    }
                }
                return { attempts, selected: attempts[attempts.length - 1] || null };
            }
            """,
            {"awemeId": video_id, "commentId": comment_id},
        )
        selected = (result or {}).get("selected") if isinstance(result, dict) else None
        attempts = (result or {}).get("attempts") if isinstance(result, dict) else []
        body = selected.get("body") if isinstance(selected, dict) else {}
        payload = dict(body) if isinstance(body, dict) else {"raw": body}
        payload.setdefault("provider", "douyin_creator_ui")
        payload.setdefault("delete_method", "creator_browser_api")
        payload.setdefault("http_status", selected.get("http_status") if isinstance(selected, dict) else 0)
        payload.setdefault("attempts", attempts)
        if not self._is_douyin_delete_success(payload):
            payload.setdefault(
                "error",
                payload.get("status_msg")
                or payload.get("message")
                or payload.get("description")
                or "creator browser api delete failed",
            )
        return payload

    async def _resolve_douyin_creator_comment_id(self, page: Any, comment: Dict[str, Any]) -> str:
        video_id = str(comment.get("video_id") or "").strip()
        original_comment_id = str(comment.get("comment_id") or "").strip()
        if not video_id:
            return original_comment_id

        result = await page.evaluate(
            """
            async ({ awemeId }) => {
                const url =
                    `/web/api/third_party/aweme/api/comment/read/aweme/v1/web/comment/list/select/` +
                    `?aweme_id=${encodeURIComponent(awemeId)}` +
                    `&cursor=0&count=50&comment_select_options=0&sort_options=0` +
                    `&channel_id=618&app_id=2906&aid=2906&device_platform=webapp`;
                const resp = await fetch(url, {
                    credentials: "include",
                    headers: { "accept": "application/json, text/plain, */*" },
                });
                const bodyText = await resp.text();
                try {
                    return bodyText ? JSON.parse(bodyText) : {};
                } catch {
                    return {};
                }
            }
            """,
            {"awemeId": video_id},
        )
        comments = result.get("comments") if isinstance(result, dict) else None
        if not isinstance(comments, list):
            return original_comment_id

        target_text = str(comment.get("comment_text") or "").strip()
        target_user = str(comment.get("commenter_name") or "").strip()
        for item in comments:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("cid") or item.get("comment_id") or item.get("id") or "").strip()
            if cid and cid == original_comment_id:
                return cid
            text = str(item.get("text") or item.get("content") or "").strip()
            user = item.get("user") if isinstance(item.get("user"), dict) else {}
            nickname = str(user.get("nickname") or user.get("unique_id") or "").strip()
            if cid and text == target_text and (not target_user or nickname == target_user):
                return cid
        return original_comment_id

    async def _send_douyin_creator_ui_reply(
        self,
        comment: Dict[str, Any],
        reply_text: str,
        account: Dict[str, Any],
    ) -> Dict[str, Any]:
        try:
            return await self._send_douyin_creator_ui_reply_inner(comment, reply_text, account)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[CommentReply] Douyin creator UI reply failed: {exc}")
            result = {
                "provider": "douyin_creator_ui",
                "http_status": 0,
                "error": str(exc),
            }
            if str(exc).startswith("creator_navigation_failed:"):
                result["error_code"] = "creator_navigation_failed"
            return result

    async def _send_douyin_creator_ui_reply_inner(
        self,
        comment: Dict[str, Any],
        reply_text: str,
        account: Dict[str, Any],
    ) -> Dict[str, Any]:
        from utils.playwright_provider import async_playwright

        storage_state = account.get("cookie") or cookie_manager._read_cookie_file(account.get("cookie_file") or "")
        if not storage_state:
            raise ValueError("account storage_state is missing")

        response_events: List[Dict[str, Any]] = []
        send_clicked = False
        playwright = await async_playwright().start()
        browser = None
        context = None
        try:
            browser, context = await self._create_douyin_account_context(
                playwright,
                account=account,
                storage_state=storage_state,
            )
            page = await context.new_page()

            async def on_response(resp: Any) -> None:
                request = getattr(resp, "request", None)
                method = str(getattr(request, "method", "") or "").upper()
                if method != "POST":
                    return
                if "comment/multi_publish" not in resp.url and "comment/reply" not in resp.url:
                    return
                try:
                    data = await resp.json()
                except Exception:
                    try:
                        data = (await resp.text())[:500]
                    except Exception:
                        data = ""
                response_events.append(
                    {
                        "url": resp.url,
                        "status": resp.status,
                        "method": method,
                        "post_data": str(getattr(request, "post_data", "") or ""),
                        "data": data,
                    }
                )

            page.on("response", on_response)
            try:
                await self._open_douyin_creator_comment_page(page)
                await page.wait_for_timeout(12000)

                dom_error = ""
                await self._select_douyin_creator_comment_video(page, comment)
                try:
                    comment_block = await self._locate_douyin_creator_comment(
                        page,
                        comment,
                        scroll_to_match=True,
                    )
                    if await self._creator_reply_is_visible(comment_block, reply_text):
                        return self._creator_dom_success(
                            reply_text,
                            already_replied=True,
                            message="creator UI already shows this reply text",
                        )

                    await self._click_creator_reply_button(comment_block)
                    await page.wait_for_timeout(800)
                    editor = await self._find_creator_reply_editor(comment_block)
                    await self._fill_creator_reply_editor(editor, reply_text, page)
                    await page.wait_for_timeout(500)
                    await self._click_creator_send_button(comment_block, page)
                    send_clicked = True
                    dom_result = await self._verify_creator_dom_reply(
                        page,
                        comment,
                        reply_text,
                        comment_block,
                    )
                    if self._is_douyin_reply_success(dom_result):
                        return dom_result
                    dom_error = str(dom_result.get("error") or "评论区未确认回复")
                except Exception as exc:  # noqa: BLE001
                    dom_error = str(exc)

                # DOM is the primary path. The page-owned API is retained as a
                # bounded fallback for layouts where the comment is rendered but
                # the reply controls are temporarily unavailable.
                browser_api_response = await self._send_douyin_creator_browser_api_reply(
                    page,
                    comment,
                    reply_text,
                )
                if self._is_douyin_reply_success(browser_api_response):
                    browser_api_response.setdefault("dom_error", dom_error)
                    return browser_api_response
                browser_api_error = str(browser_api_response.get("error") or "")
            finally:
                try:
                    if account.get("cookie_file"):
                        await context.storage_state(path=str(Path(settings.COOKIE_FILES_DIR) / account["cookie_file"]))
                except Exception:
                    pass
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
            try:
                await playwright.stop()
            except Exception:
                pass

        publish_event = self._pick_douyin_creator_publish_event(response_events, comment, reply_text)
        if publish_event:
            data = publish_event.get("data")
            payload = data if isinstance(data, dict) else {"raw": data}
            payload.setdefault("provider", "douyin_creator_ui")
            payload.setdefault("http_status", publish_event.get("status"))
            payload.setdefault("reply_method", "creator_dom")
            return payload
        return {
            "provider": "douyin_creator_ui",
            "http_status": 0,
            "reply_method": "creator_dom",
            "error": (
                "评论 DOM 回复未确认，且页面接口回退失败"
                + (f"：{dom_error}" if dom_error else "")
                + (f"；{browser_api_error}" if browser_api_error else "")
            ),
            "send_clicked": send_clicked,
        }

    async def _open_douyin_creator_comment_page(self, page: Any) -> Dict[str, Any]:
        """Open a usable creator session without relying only on the deep link."""
        errors: List[str] = []
        home_loaded = False

        for url in (DOUYIN_CREATOR_HOME_URL, DOUYIN_CREATOR_COMMENT_URL):
            try:
                response = await page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                status = int(response.status) if response is not None else 0
                if status >= 400:
                    raise RuntimeError(f"HTTP {status} at {url}")
                if url == DOUYIN_CREATOR_HOME_URL:
                    home_loaded = True
                    await page.wait_for_timeout(1500)
                    continue
                return {"url": page.url, "home_loaded": home_loaded, "comment_loaded": True}
            except Exception as exc:  # noqa: BLE001
                errors.append(self._format_user_facing_browser_error(str(exc)))

        if home_loaded:
            # The failed deep-link may leave the page on a provider error
            # document. Re-open the known-good home before using page-owned APIs.
            try:
                await page.goto(
                    DOUYIN_CREATOR_HOME_URL,
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(self._format_user_facing_browser_error(str(exc)))
                raise RuntimeError(
                    f"creator_navigation_failed: {errors[-1] or 'creator home reload failed'}"
                ) from exc
            logger.warning(
                "[CommentReply] creator comment route unavailable; using loaded creator home for page API: %s",
                errors[-1] if errors else "unknown error",
            )
            return {"url": page.url, "home_loaded": True, "comment_loaded": False}

        detail = next((item for item in errors if item), "unknown creator page error")
        raise RuntimeError(f"creator_navigation_failed: {detail}")

    async def _send_douyin_creator_browser_api_reply(
        self,
        page: Any,
        comment: Dict[str, Any],
        reply_text: str,
    ) -> Dict[str, Any]:
        video_id = str(comment.get("video_id") or "").strip()
        comment_id = str(comment.get("comment_id") or "").strip()
        if not video_id or not comment_id:
            return {
                "provider": "douyin_creator_ui",
                "reply_method": "creator_browser_api",
                "http_status": 0,
                "error": "missing video_id or comment_id",
            }

        result = await page.evaluate(
            """
            async ({ awemeId, commentId, text }) => {
                const url =
                    `/aweme/janus/creator/comment/aweme/v1/web/comment/multi_publish/` +
                    `?aweme_id=${encodeURIComponent(awemeId)}` +
                    `&text=${encodeURIComponent(text)}` +
                    `&reply_to_comment_ids=${encodeURIComponent(commentId)}` +
                    `&channel_id=618&aid=2906&device_platform=webapp`;
                const resp = await fetch(url, {
                    method: "POST",
                    credentials: "include",
                    headers: { "accept": "application/json, text/plain, */*" },
                });
                const bodyText = await resp.text();
                let body = null;
                try {
                    body = bodyText ? JSON.parse(bodyText) : {};
                } catch {
                    body = { raw: bodyText.slice(0, 1000) };
                }
                return { http_status: resp.status, body };
            }
            """,
            {
                "awemeId": video_id,
                "commentId": comment_id,
                "text": reply_text,
            },
        )
        body = result.get("body") if isinstance(result, dict) else {}
        payload = dict(body) if isinstance(body, dict) else {"raw": body}
        payload.setdefault("provider", "douyin_creator_ui")
        payload.setdefault("reply_method", "creator_browser_api")
        payload.setdefault("http_status", result.get("http_status") if isinstance(result, dict) else 0)
        if payload.get("http_status") != 200:
            payload.setdefault("error", f"creator browser api reply failed: HTTP {payload.get('http_status')}")
        return payload

    async def _select_douyin_creator_comment_video(self, page: Any, comment: Dict[str, Any]) -> None:
        video_id = str(comment.get("video_id") or "").strip()
        title = str(comment.get("video_title") or "").strip()
        publish_text = self._douyin_creator_video_publish_text(comment)
        if not video_id:
            return
        try:
            current_text = await page.locator("body").inner_text(timeout=5000)
            if video_id in current_text:
                return
            if title and title in current_text and (not publish_text or publish_text in current_text):
                return
        except Exception:
            pass
        if not title:
            return

        choose_button = page.locator("button").filter(has_text="选择作品").first
        await choose_button.click(timeout=10000)
        await page.wait_for_timeout(2500)

        candidates = page.locator(".container-Lkxos9").filter(has_text=title)
        if publish_text:
            dated_candidates = candidates.filter(has_text=publish_text)
            if await dated_candidates.count() > 0:
                candidates = dated_candidates

        count = await candidates.count()
        if count <= 0:
            raise ValueError(f"creator video not found: title={title}, publish={publish_text or '-'}")

        await candidates.first.click(timeout=10000)
        await page.wait_for_timeout(8000)

    def _douyin_creator_video_publish_text(self, comment: Dict[str, Any]) -> str:
        video_id = str(comment.get("video_id") or "").strip()
        if not video_id:
            return ""
        try:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT publish_date, publish_time
                    FROM video_analytics
                    WHERE platform = ? AND account_id = ? AND video_id = ?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    ("douyin", comment.get("account_id"), video_id),
                ).fetchone()
        except Exception:
            row = None
        if not row:
            return ""

        value = (row["publish_date"] if "publish_date" in row.keys() else "") or (
            row["publish_time"] if "publish_time" in row.keys() else ""
        )
        if not value:
            return ""
        parsed = self._parse_iso_datetime(value)
        if not parsed:
            try:
                parsed = datetime.strptime(str(value)[:16], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
            except Exception:
                return ""
        return parsed.strftime("发布于%Y年%m月%d日 %H:%M")

    @staticmethod
    def _normalize_comment_match_text(value: Any) -> str:
        return re.sub(r"\s+", " ", str(value or "").replace("\u200b", "")).strip().casefold()

    async def _creator_reply_is_visible(self, comment_block: Any, reply_text: str) -> bool:
        try:
            block_text = await comment_block.inner_text(timeout=3000)
        except TypeError:
            block_text = await comment_block.inner_text()
        except Exception:
            return False
        normalized_block = str(block_text or "")
        return (
            str(reply_text or "").strip() in normalized_block
            and ("作者" in normalized_block or "回复" in normalized_block)
        )

    async def _click_creator_reply_button(self, comment_block: Any) -> None:
        for selector in (".item-M3fSkJ", '[role="button"]', "button"):
            controls = comment_block.locator(selector)
            try:
                count = await controls.count()
            except Exception:
                continue
            for index in range(int(count)):
                control = controls.nth(index)
                try:
                    label = str(await control.inner_text(timeout=1500) or "").strip()
                except Exception:
                    continue
                if label == "回复" or ("回复" in label and "回复内容" not in label):
                    await control.click(timeout=10000)
                    return
        try:
            await comment_block.get_by_text("回复", exact=True).click(timeout=10000)
            return
        except Exception as exc:
            raise ValueError("creator reply button not found") from exc

    async def _find_creator_reply_editor(self, comment_block: Any) -> Any:
        for selector in (
            '[contenteditable="true"][placeholder^="回复"]',
            '[contenteditable="true"]',
            'textarea[placeholder*="回复"]',
        ):
            editor = comment_block.locator(selector).first
            try:
                if await editor.count() > 0:
                    return editor
            except Exception:
                continue
        raise ValueError("creator reply editor not found")

    async def _fill_creator_reply_editor(self, editor: Any, reply_text: str, page: Any) -> None:
        try:
            await editor.fill(reply_text)
            return
        except Exception:
            await editor.click(timeout=10000)
            await page.keyboard.type(reply_text, delay=60)

    async def _click_creator_send_button(self, comment_block: Any, page: Any) -> None:
        for selector in ('button', '[role="button"]', "text=发送"):
            buttons = comment_block.locator(selector)
            try:
                count = await buttons.count()
            except Exception:
                continue
            for index in range(int(count) - 1, -1, -1):
                button = buttons.nth(index)
                try:
                    label = str(await button.inner_text(timeout=1500) or "").strip()
                except Exception:
                    continue
                if label == "发送" or "发送" in label:
                    await button.click(timeout=10000)
                    return
        try:
            await page.get_by_role("button", name="发送", exact=True).click(timeout=10000)
            return
        except Exception as exc:
            raise ValueError("creator reply send button not found") from exc

    @staticmethod
    def _creator_dom_success(
        reply_text: str,
        *,
        already_replied: bool = False,
        message: str = "creator DOM reply confirmed",
    ) -> Dict[str, Any]:
        return {
            "provider": "douyin_creator_ui",
            "http_status": 200,
            "status_code": 0,
            "reply_method": "creator_dom",
            "verified": True,
            "already_replied": already_replied,
            "content": reply_text,
            "message": message,
        }

    async def _verify_creator_dom_reply(
        self,
        page: Any,
        comment: Dict[str, Any],
        reply_text: str,
        comment_block: Any,
    ) -> Dict[str, Any]:
        for _ in range(12):
            if await self._creator_reply_is_visible(comment_block, reply_text):
                return self._creator_dom_success(reply_text)

            try:
                fresh_block = await self._locate_douyin_creator_comment(
                    page,
                    comment,
                    scroll_to_match=False,
                )
                comment_block = fresh_block
                if await self._creator_reply_is_visible(comment_block, reply_text):
                    return self._creator_dom_success(reply_text)
            except Exception:
                pass
            await page.wait_for_timeout(1000)

        return {
            "provider": "douyin_creator_ui",
            "http_status": 0,
            "reply_method": "creator_dom",
            "verified": False,
            "error": "已点击发送，但评论区未确认回复内容",
        }

    async def _locate_douyin_creator_comment(
        self,
        page: Any,
        comment: Dict[str, Any],
        *,
        scroll_to_match: bool = True,
    ) -> Any:
        target_comment_id = str(comment.get("comment_id") or "").strip()
        target_commenter_id = str(comment.get("commenter_id") or "").strip()
        target_commenter = self._normalize_comment_match_text(comment.get("commenter_name"))
        target_text = self._normalize_comment_match_text(comment.get("comment_text"))
        selectors = (
            '[data-comment-id]',
            '[data-cid]',
            '[data-e2e="comment-item"]',
            '[class*="comment-item"]',
            ".container-sXKyMs",
            '[data-e2e*="comment"]',
        )
        rounds = 13 if scroll_to_match else 1

        for round_index in range(rounds):
            for selector in selectors:
                blocks = page.locator(selector)
                try:
                    count = min(int(await blocks.count()), 200)
                except Exception:
                    continue
                if count <= 0:
                    continue

                try:
                    metadata = await blocks.evaluate_all(
                        """
                        (nodes) => nodes.map((el, index) => {
                            const values = [];
                            const collect = (node) => {
                                if (!node) return;
                                for (const name of [
                                    'data-comment-id', 'data-cid', 'data-id',
                                    'data-user-id', 'data-sec-uid', 'data-uid'
                                ]) {
                                    const value = node.getAttribute(name);
                                    if (value) values.push(String(value));
                                }
                            };
                            collect(el);
                            el.querySelectorAll('[data-comment-id], [data-cid], [data-user-id], [data-sec-uid], [data-uid]')
                                .forEach(collect);
                            return {
                                index,
                                text: String(el.innerText || el.textContent || ''),
                                values,
                            };
                        })
                        """
                    )
                except Exception:
                    metadata = []

                best_index = None
                best_score = 0
                for item in metadata if isinstance(metadata, list) else []:
                    if not isinstance(item, dict):
                        continue
                    values = {str(value).strip() for value in item.get("values") or [] if str(value).strip()}
                    node_text = self._normalize_comment_match_text(item.get("text"))
                    score = 0
                    if target_comment_id and target_comment_id in values:
                        score += 1000
                    if target_commenter_id and target_commenter_id in values:
                        score += 500
                    if target_text and target_text in node_text:
                        score += 100
                    if target_commenter and target_commenter in node_text:
                        score += 40
                    if score > best_score:
                        best_index = int(item.get("index") or 0)
                        best_score = score
                if best_index is not None and best_score > 0:
                    result = blocks.nth(best_index)
                    try:
                        await result.scroll_into_view_if_needed(timeout=3000)
                    except Exception:
                        pass
                    return result

            if round_index + 1 >= rounds:
                break
            try:
                await page.mouse.wheel(0, 900)
            except Exception:
                try:
                    await page.keyboard.press("PageDown")
                except Exception:
                    pass
            await page.wait_for_timeout(350)

        raise ValueError(
            "COMMENT_NOT_VISIBLE: creator comment not found "
            f"comment_id={target_comment_id or '-'}, "
            f"commenter={comment.get('commenter_name') or '-'}, "
            f"text={comment.get('comment_text') or '-'}"
        )

    def _pick_douyin_creator_publish_event(
        self,
        events: List[Dict[str, Any]],
        comment: Dict[str, Any],
        reply_text: str,
    ) -> Optional[Dict[str, Any]]:
        for event in reversed(events):
            if self._douyin_reply_event_matches(event, comment, reply_text):
                return event
        return None

    def _douyin_reply_event_matches(
        self,
        event: Dict[str, Any],
        comment: Dict[str, Any],
        reply_text: str,
    ) -> bool:
        if str(event.get("method") or "").upper() != "POST":
            return False

        url = str(event.get("url") or "")
        if "comment/multi_publish" not in url and "comment/reply" not in url:
            return False

        values: Dict[str, str] = {}

        def add_values(payload: Any) -> None:
            if not isinstance(payload, dict):
                return
            for key, value in payload.items():
                if isinstance(value, list):
                    if value:
                        values[str(key)] = str(value[0])
                elif value is not None:
                    values[str(key)] = str(value)

        add_values(parse_qs(urlparse(url).query, keep_blank_values=True))
        post_data = str(event.get("post_data") or "").strip()
        if post_data:
            try:
                parsed_body = json.loads(post_data)
            except Exception:
                parsed_body = parse_qs(post_data, keep_blank_values=True)
            add_values(parsed_body)

        expected_video = str(comment.get("video_id") or "").strip()
        expected_comment = str(comment.get("comment_id") or "").strip()
        expected_text = str(reply_text or "").strip()
        request_video = values.get("aweme_id") or values.get("item_id") or ""
        request_comment = (
            values.get("reply_to_comment_ids")
            or values.get("reply_id")
            or values.get("comment_id")
            or ""
        )
        request_text = values.get("text") or values.get("content") or ""
        return (
            bool(expected_video and expected_comment and expected_text)
            and request_video == expected_video
            and expected_comment in {item.strip() for item in request_comment.split(",") if item.strip()}
            and request_text == expected_text
        )

    def _is_target_closed_error(self, exc: Exception) -> bool:
        text = str(exc).lower()
        return "target page, context or browser has been closed" in text or "target closed" in text

    def _format_user_facing_browser_error(self, message: str) -> str:
        text = str(message or "").strip()
        if not text:
            return ""
        replacements = (
            ("Page.wait_for_timeout: Target page, context or browser has been closed", "页面等待时浏览器或页面已关闭"),
            ("Target page, context or browser has been closed", "浏览器页面已关闭"),
            ("Target closed", "浏览器页面已关闭"),
            ("Page.goto: net::ERR_NAME_NOT_RESOLVED", "页面打开失败：域名解析失败"),
            ("Page.goto: net::ERR_CONNECTION_CLOSED", "页面打开失败：连接被关闭"),
            ("net::ERR_NAME_NOT_RESOLVED", "域名解析失败"),
            ("net::ERR_CONNECTION_CLOSED", "连接被关闭"),
            ("net::ERR_PROXY_CONNECTION_FAILED", "代理连接失败"),
            ("net::ERR_TIMED_OUT", "连接超时"),
        )
        for source, target in replacements:
            text = text.replace(source, target)
        if "Call log:" in text:
            text = text.split("Call log:", 1)[0].strip()
        return text

    def _douyin_creator_launch_kwargs(self) -> Dict[str, Any]:
        chrome_path = self._resolve_douyin_creator_chrome_path()
        kwargs: Dict[str, Any] = {
            "headless": False,
            "args": [
                "--disable-quic",
                "--disable-http2",
                "--disable-blink-features=AutomationControlled",
            ],
        }
        if chrome_path and Path(str(chrome_path)).is_file():
            kwargs["executable_path"] = str(chrome_path)
            logger.info(f"[CommentReply] use creator browser: {chrome_path}")
        else:
            logger.warning("[CommentReply] packaged Chrome not found, fallback to runtime browser")
        return kwargs

    def _resolve_account_proxy_config(self, account_id: str) -> Optional[Dict[str, str]]:
        from myUtils.account_network import resolve_account_network
        from fastapi_app.services.ip_pool_service import get_ip_pool_service

        network = resolve_account_network(
            str(account_id or "").strip(),
            platform="douyin",
            ip_service=get_ip_pool_service(),
        )
        return network.get("proxy")

    async def _create_douyin_account_context(
        self,
        playwright: Any,
        *,
        account: Dict[str, Any],
        storage_state: Any,
    ) -> tuple[Any, Any]:
        from myUtils.playwright_context_factory import create_context_with_policy

        account_id = str(account.get("account_id") or "").strip()
        if not account_id:
            raise ValueError("account_id is missing")

        launch_kwargs = self._douyin_creator_launch_kwargs()
        from myUtils.account_network import resolve_account_network
        from fastapi_app.services.ip_pool_service import get_ip_pool_service

        network = resolve_account_network(
            account_id,
            platform="douyin",
            ip_service=get_ip_pool_service(),
        )
        proxy = network.get("proxy")
        disable_proxy = bool(network.get("disable_proxy", not proxy))
        if proxy:
            launch_kwargs["proxy"] = proxy

        browser, context, _, _ = await create_context_with_policy(
            playwright,
            platform="douyin",
            account_id=account_id,
            headless=False,
            storage_state=storage_state,
            force_ephemeral=True,
            launch_kwargs=launch_kwargs,
            disable_proxy=disable_proxy,
            ignore_policy_proxy=True,
            # Patchright init-script transport can make direct creator-center
            # navigation fail with ERR_NAME_NOT_RESOLVED. Keep the stable
            # account fingerprint context options, but let this page load
            # with the browser's native navigation path.
            enable_fingerprint_init_script=False,
            enable_stealth_init_script=False,
            require_fingerprint=True,
        )
        return browser, context

    def _httpx_proxy_for_account(self, account_id: str) -> Any:
        import httpx

        proxy = self._resolve_account_proxy_config(account_id)
        if not proxy:
            return None
        auth = None
        if proxy.get("username"):
            auth = (proxy.get("username") or "", proxy.get("password") or "")
        return httpx.Proxy(proxy["server"], auth=auth)

    def _resolve_douyin_creator_chrome_path(self) -> str:
        candidates: List[Path] = []
        for value in (os.getenv("DOUYIN_CREATOR_CHROME_PATH"),):
            if value:
                candidates.append(Path(value))

        browser_roots = [
            os.getenv("PLAYWRIGHT_BROWSERS_PATH"),
            os.getenv("SYNAPSE_RESOURCES_PATH") and str(Path(os.getenv("SYNAPSE_RESOURCES_PATH", "")) / "browsers"),
            os.getenv("SYNAPSE_APP_ROOT") and str(Path(os.getenv("SYNAPSE_APP_ROOT", "")) / "browsers"),
        ]
        for root_value in browser_roots:
            if not root_value:
                continue
            root = Path(root_value)
            candidates.extend(
                [
                    root / "chromium" / "hibbiki-149.0.7827.201" / "Chrome-bin" / "chrome.exe",
                    root / "chromium" / "chrome-win" / "chrome.exe",
                    root / "chromium" / "chrome-win64" / "chrome.exe",
                ]
            )
            try:
                candidates.extend(root.glob("chromium/*/Chrome-bin/chrome.exe"))
                candidates.extend(root.glob("chromium/*/chrome-win*/chrome.exe"))
            except Exception:
                pass

        for value in (os.getenv("LOCAL_CHROME_PATH"),):
            if value:
                candidates.append(Path(value))
        try:
            from config.conf import LOCAL_CHROME_PATH

            if LOCAL_CHROME_PATH:
                candidates.append(Path(LOCAL_CHROME_PATH))
        except Exception:
            pass

        seen = set()
        for candidate in candidates:
            key = str(candidate)
            if key in seen:
                continue
            seen.add(key)
            if candidate.is_file():
                return str(candidate)
        return ""

    async def _send_douyin_openapi_reply(
        self,
        comment: Dict[str, Any],
        reply_text: str,
        config: Dict[str, Any],
    ) -> Dict[str, Any]:
        import httpx

        url = config.get("reply_url") or DOUYIN_OPENAPI_COMMENT_REPLY_URL
        params = {"open_id": config["open_id"]}
        headers = {
            "Content-Type": "application/json",
            "access-token": config["access_token"],
        }
        body = {
            "item_id": str(comment["video_id"]),
            "comment_id": str(comment["comment_id"]),
            "content": reply_text,
        }
        proxy = self._httpx_proxy_for_account(str(comment.get("account_id") or ""))
        async with httpx.AsyncClient(
            timeout=30,
            follow_redirects=False,
            proxy=proxy,
            trust_env=False,
        ) as client:
            response = await client.post(url, params=params, headers=headers, json=body)

        content_type = response.headers.get("content-type", "")
        try:
            payload: Dict[str, Any] = response.json() if response.text else {}
        except Exception:
            payload = {"raw": response.text[:500]}

        payload.setdefault("provider", "douyin_openapi")
        payload.setdefault("http_status", response.status_code)
        payload.setdefault("content_type", content_type)
        if response.status_code != 200:
            payload.setdefault(
                "error",
                f"抖音开放平台评论回复失败：HTTP {response.status_code}。",
            )
        data_block = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        business_code = data_block.get("error_code", payload.get("error_code", payload.get("code")))
        if business_code not in (None, 0, "0"):
            payload.setdefault(
                "error",
                self._format_douyin_oauth_error(data_block or payload, "抖音开放平台评论回复失败"),
            )
        return payload

    async def _send_douyin_web_reply(
        self,
        comment: Dict[str, Any],
        reply_text: str,
        account: Dict[str, Any],
    ) -> Dict[str, Any]:
        cookie_header = self._cookie_header_for_account(account)
        if not cookie_header:
            raise ValueError("account cookie is missing or empty")

        douyin_root = Path(settings.BASE_DIR) / "douyin_tiktok_api"
        if str(douyin_root) not in sys.path:
            sys.path.insert(0, str(douyin_root))

        from crawlers.douyin.web.endpoints import DouyinAPIEndpoints  # type: ignore
        from crawlers.douyin.web.models import BaseRequestModel  # type: ignore
        from crawlers.douyin.web.utils import BogusManager  # type: ignore
        import httpx

        user_agent = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        )
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Origin": "https://www.douyin.com",
            "Referer": f"https://www.douyin.com/video/{comment['video_id']}",
            "User-Agent": user_agent,
            "Cookie": cookie_header,
        }
        params = BaseRequestModel().dict()
        params["msToken"] = ""
        a_bogus = BogusManager.ab_model_2_endpoint(params, user_agent)
        endpoint = f"{DouyinAPIEndpoints.POST_COMMENT_PUBLISH}?{urlencode(params)}&a_bogus={a_bogus}"
        data = {
            "aweme_id": comment["video_id"],
            "text": reply_text,
            "reply_id": comment["comment_id"],
            "reply_to_reply_id": comment["comment_id"],
            "text_extra": "[]",
            "image_extra": "[]",
        }
        proxy = self._httpx_proxy_for_account(str(account.get("account_id") or ""))
        async with httpx.AsyncClient(
            timeout=30,
            follow_redirects=False,
            proxy=proxy,
            trust_env=False,
        ) as client:
            response = await client.post(endpoint, headers=headers, data=data)

        content_type = response.headers.get("content-type", "")
        try:
            payload: Dict[str, Any] = response.json() if response.text else {}
        except Exception:
            payload = {"raw": response.text[:500]}

        payload.setdefault("http_status", response.status_code)
        if response.status_code != 200:
            payload.setdefault(
                "error",
                f"抖音拒绝评论发布：HTTP {response.status_code}。"
                "当前直连接口被平台风控拦截，需要改走浏览器态回复或重新登录账号。",
            )
            payload.setdefault("content_type", content_type)
        return payload

    def _douyin_openapi_config(self, account: Dict[str, Any]) -> Dict[str, Any]:
        note_payload: Dict[str, Any] = {}
        note = account.get("note")
        if isinstance(note, str) and note.strip().startswith("{"):
            try:
                parsed = json.loads(note)
                if isinstance(parsed, dict):
                    note_payload = parsed
            except Exception:
                note_payload = {}

        binding = self._get_douyin_oauth_binding(str(account.get("account_id") or ""))
        access_token = self._first_config_value(
            binding or {},
            account,
            note_payload,
            (
                "douyin_access_token",
                "douyin_open_access_token",
                "open_access_token",
                "access_token",
            ),
        ) or os.getenv("DOUYIN_OPEN_ACCESS_TOKEN", "").strip()
        open_id = self._first_config_value(
            binding or {},
            account,
            note_payload,
            ("douyin_open_id", "open_id"),
        ) or os.getenv("DOUYIN_OPEN_ID", "").strip()
        reply_url = (
            self._first_config_value(binding or {}, account, note_payload, ("douyin_comment_reply_url",))
            or os.getenv("DOUYIN_COMMENT_REPLY_URL", "").strip()
            or DOUYIN_OPENAPI_COMMENT_REPLY_URL
        )

        missing = []
        if not access_token:
            missing.append("access_token")
        if not open_id:
            missing.append("open_id")
        return {
            "available": not missing,
            "missing": missing,
            "access_token": access_token,
            "open_id": open_id,
            "reply_url": reply_url,
        }

    def _first_config_value(
        self,
        *sources_and_keys: Any,
    ) -> str:
        *sources, keys = sources_and_keys
        for source in sources:
            if not isinstance(source, dict):
                continue
            for key in keys:
                value = source.get(key)
                if value is not None and str(value).strip():
                    return str(value).strip()
        return ""

    async def _ensure_douyin_oauth_token(self, account_id: str) -> Optional[Dict[str, Any]]:
        binding = self._get_douyin_oauth_binding(account_id)
        if not binding:
            return None
        if not self._douyin_token_needs_refresh(binding):
            return binding
        try:
            return await self._refresh_douyin_oauth_binding(account_id, binding)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[CommentReply] Douyin OpenAPI token refresh failed for {account_id}: {exc}")
            return binding

    async def _request_douyin_access_token(self, code: str) -> Dict[str, Any]:
        import httpx

        client_key = self._douyin_client_key()
        client_secret = self._douyin_client_secret()
        if not client_key or not client_secret:
            raise ValueError("未配置 DOUYIN_OPEN_CLIENT_KEY/DOUYIN_OPEN_CLIENT_SECRET")
        data = {
            "client_key": client_key,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
        }
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            response = await client.post(
                DOUYIN_OPENAPI_ACCESS_TOKEN_URL,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=data,
            )
        try:
            payload: Dict[str, Any] = response.json() if response.text else {}
        except Exception:
            payload = {"raw": response.text[:500]}
        payload.setdefault("http_status", response.status_code)
        return payload

    async def _refresh_douyin_oauth_binding(
        self,
        account_id: str,
        binding: Dict[str, Any],
    ) -> Dict[str, Any]:
        import httpx

        client_key = self._douyin_client_key()
        if not client_key:
            raise ValueError("未配置 DOUYIN_OPEN_CLIENT_KEY，无法刷新抖音 access_token")
        data = {
            "client_key": client_key,
            "grant_type": "refresh_token",
            "refresh_token": binding["refresh_token"],
        }
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            response = await client.post(
                DOUYIN_OPENAPI_REFRESH_TOKEN_URL,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=data,
            )
        try:
            payload: Dict[str, Any] = response.json() if response.text else {}
        except Exception:
            payload = {"raw": response.text[:500]}
        payload.setdefault("http_status", response.status_code)

        token_data = self._extract_douyin_token_data(payload)
        if token_data.get("error_code") not in (None, 0, "0"):
            raise ValueError(self._format_douyin_oauth_error(token_data, "抖音 refresh_token 刷新失败"))
        if not token_data.get("access_token"):
            raise ValueError(f"抖音 refresh_token 响应缺少 access_token: {payload}")

        merged = dict(binding)
        merged.update(token_data)
        if not merged.get("refresh_token"):
            merged["refresh_token"] = binding.get("refresh_token")
        if not merged.get("open_id"):
            merged["open_id"] = binding.get("open_id")
        if not merged.get("scope"):
            merged["scope"] = binding.get("scope") or DOUYIN_OPENAPI_DEFAULT_SCOPE
        return self._save_douyin_oauth_token(
            account_id=account_id,
            token_data=merged,
            raw_response=payload,
            fallback_scope=binding.get("scope") or DOUYIN_OPENAPI_DEFAULT_SCOPE,
        )

    def _save_douyin_oauth_token(
        self,
        *,
        account_id: str,
        token_data: Dict[str, Any],
        raw_response: Dict[str, Any],
        fallback_scope: str,
    ) -> Dict[str, Any]:
        now = now_beijing_iso()
        expires_at = self._expires_at_from_seconds(token_data.get("expires_in")) or str(token_data.get("expires_at") or "")
        refresh_expires_at = self._expires_at_from_seconds(token_data.get("refresh_expires_in")) or str(
            token_data.get("refresh_expires_at") or ""
        )
        scope = str(token_data.get("scope") or fallback_scope or DOUYIN_OPENAPI_DEFAULT_SCOPE)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO douyin_openapi_tokens (
                    account_id, open_id, access_token, refresh_token, scope,
                    expires_at, refresh_expires_at, raw_response, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    open_id = excluded.open_id,
                    access_token = excluded.access_token,
                    refresh_token = excluded.refresh_token,
                    scope = excluded.scope,
                    expires_at = excluded.expires_at,
                    refresh_expires_at = excluded.refresh_expires_at,
                    raw_response = excluded.raw_response,
                    updated_at = excluded.updated_at
                """,
                (
                    account_id,
                    str(token_data.get("open_id") or ""),
                    str(token_data.get("access_token") or ""),
                    str(token_data.get("refresh_token") or ""),
                    scope,
                    expires_at,
                    refresh_expires_at,
                    json.dumps(raw_response, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            conn.commit()
        return self._get_douyin_oauth_binding(account_id) or {}

    def _get_douyin_oauth_binding(self, account_id: str) -> Optional[Dict[str, Any]]:
        if not account_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM douyin_openapi_tokens WHERE account_id = ?",
                (account_id,),
            ).fetchone()
        if not row:
            return None
        payload = dict(row)
        payload["douyin_open_id"] = payload.get("open_id")
        payload["douyin_access_token"] = payload.get("access_token")
        payload["douyin_refresh_token"] = payload.get("refresh_token")
        return payload

    def _consume_douyin_oauth_state(self, state: Optional[str]) -> Optional[Dict[str, Any]]:
        if not state:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM douyin_openapi_oauth_states WHERE state = ?",
                (state,),
            ).fetchone()
            if row:
                conn.execute("DELETE FROM douyin_openapi_oauth_states WHERE state = ?", (state,))
                conn.commit()
        return dict(row) if row else None

    def _extract_douyin_token_data(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        return dict(data or {})

    def _format_douyin_oauth_error(self, token_data: Dict[str, Any], prefix: str) -> str:
        description = (
            token_data.get("description")
            or token_data.get("message")
            or token_data.get("msg")
            or token_data.get("error_msg")
            or token_data.get("error")
            or "未知错误"
        )
        error_code = token_data.get("error_code", token_data.get("code"))
        return f"{prefix}: {description} (error_code={error_code})"

    def _douyin_token_needs_refresh(self, binding: Optional[Dict[str, Any]]) -> bool:
        if not binding or not binding.get("refresh_token"):
            return False
        expires_at = self._parse_iso_datetime(binding.get("expires_at"))
        if not expires_at:
            return True
        now = datetime.now(timezone.utc)
        return expires_at <= now + timedelta(seconds=DOUYIN_OPENAPI_REFRESH_LEEWAY_SECONDS)

    def _expires_at_from_seconds(self, value: Any) -> str:
        try:
            seconds = int(value or 0)
        except Exception:
            seconds = 0
        if seconds <= 0:
            return ""
        return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()

    def _parse_iso_datetime(self, value: Any) -> Optional[datetime]:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except Exception:
            return None

    def _douyin_client_key(self) -> str:
        return (os.getenv("DOUYIN_OPEN_CLIENT_KEY") or os.getenv("DOUYIN_CLIENT_KEY") or "").strip()

    def _douyin_client_secret(self) -> str:
        return (os.getenv("DOUYIN_OPEN_CLIENT_SECRET") or os.getenv("DOUYIN_CLIENT_SECRET") or "").strip()

    def _douyin_redirect_uri(self) -> str:
        return (
            os.getenv("DOUYIN_OPEN_REDIRECT_URI")
            or os.getenv("DOUYIN_REDIRECT_URI")
            or "http://127.0.0.1:7000/api/v1/comment-replies/douyin/oauth/callback"
        ).strip()

    def get_reply_capabilities(self) -> Dict[str, Any]:
        env_config = self._douyin_openapi_config({})
        return {
            "supported_platforms": ["douyin"],
            "douyin": {
                "send_modes": ["creator_ui", "openapi", "legacy_web"],
                "openapi_available": env_config["available"],
                "openapi_missing": env_config["missing"],
                "openapi_scope": "item.comment",
                "openapi_reply_url": DOUYIN_OPENAPI_COMMENT_REPLY_URL,
                "oauth_authorize_url": DOUYIN_OPENAPI_AUTHORIZE_URL,
                "oauth_configured": bool(self._douyin_client_key() and self._douyin_client_secret()),
            },
        }

    def _is_douyin_reply_success(self, response: Dict[str, Any]) -> bool:
        if not isinstance(response, dict):
            return False
        if response.get("http_status") not in (None, 200):
            return False
        if response.get("provider") == "douyin_openapi":
            data_block = response.get("data") if isinstance(response.get("data"), dict) else {}
            code = data_block.get("error_code", response.get("err_no", response.get("error_code", response.get("code"))))
            if code in (0, "0", None):
                return not response.get("error")
            return False
        if response.get("already_replied") or response.get("submitted_after_browser_closed"):
            return True
        codes = [
            response.get("status_code"),
            response.get("error_code"),
            response.get("code"),
        ]
        present_codes = [code for code in codes if code is not None]
        if not present_codes:
            return False
        return all(code in (0, "0") for code in present_codes) and not response.get("error")

    def _is_douyin_delete_success(self, response: Dict[str, Any]) -> bool:
        if not isinstance(response, dict):
            return False
        if response.get("http_status") not in (None, 200):
            return False
        if response.get("status_code") == 0 or response.get("error_code") == 0 or response.get("code") == 0:
            return True
        if isinstance(response.get("data"), dict):
            data = response["data"]
            if data.get("status_code") == 0 or data.get("error_code") == 0 or data.get("code") == 0:
                return True
        return False

    def _mark_reply_pending(self, comment_db_id: int, reply_text: str) -> Dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE comment_items
                SET status = 'pending_review', reply_text = ?, reply_error = NULL
                WHERE id = ?
                """,
                (reply_text, comment_db_id),
            )
            conn.commit()
        return {"sent": False, "comment": self.get_comment(comment_db_id), "platform_response": None}

    def _mark_replied(self, comment_db_id: int, reply_text: str, response: Dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE comment_items
                SET status = 'replied', reply_text = ?, replied_at = ?, reply_error = NULL, raw_data = raw_data
                WHERE id = ?
                """,
                (reply_text, now_beijing_iso(), comment_db_id),
            )
            conn.commit()

    def _mark_reply_failed(self, comment_db_id: int, reply_text: str, response: Dict[str, Any]) -> None:
        error = response.get("error") if isinstance(response, dict) else str(response)
        if not error and isinstance(response, dict):
            error = (
                response.get("status_msg")
                or response.get("message")
                or response.get("description")
                or response.get("err_msg")
                or response.get("msg")
                or response.get("prompts")
                or (
                    response.get("data", {}).get("description")
                    if isinstance(response.get("data"), dict)
                    else None
                )
                or json.dumps(response, ensure_ascii=False)
            )
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE comment_items
                SET status = 'reply_failed', reply_text = ?, reply_error = ?
                WHERE id = ?
                """,
                (reply_text, str(error or "reply failed"), comment_db_id),
            )
            conn.commit()

    def _mark_deleted(self, comment_db_id: int, response: Dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE comment_items
                SET status = 'deleted', deleted_at = ?, delete_error = NULL, reply_error = NULL
                WHERE id = ?
                """,
                (now_beijing_iso(), comment_db_id),
            )
            conn.commit()

    def _mark_delete_failed(self, comment_db_id: int, response: Dict[str, Any]) -> None:
        error = response.get("error") if isinstance(response, dict) else str(response)
        if not error and isinstance(response, dict):
            error = (
                response.get("status_msg")
                or response.get("message")
                or response.get("description")
                or response.get("err_msg")
                or response.get("msg")
                or response.get("prompts")
                or json.dumps(response, ensure_ascii=False)
            )
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE comment_items
                SET status = 'delete_failed', delete_error = ?
                WHERE id = ?
                """,
                (str(error or "delete failed"), comment_db_id),
            )
            conn.commit()

    def _safe_int(self, value: Any) -> int:
        try:
            return int(value or 0)
        except Exception:
            return 0


comment_reply_service = CommentReplyService()
