import json
import os
import asyncio
import random
import re
import secrets
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

from fastapi_app.core.config import settings
from fastapi_app.core.logger import logger
from fastapi_app.core.timezone_utils import now_beijing_iso
from myUtils.cookie_manager import cookie_manager


DB_PATH = Path(settings.DATABASE_PATH)
SUPPORTED_PLATFORMS = {"douyin"}
DOUYIN_OPENAPI_COMMENT_REPLY_URL = "https://open.douyin.com/item/comment/reply/"
DOUYIN_OPENAPI_AUTHORIZE_URL = "https://open.douyin.com/platform/oauth/connect"
DOUYIN_OPENAPI_ACCESS_TOKEN_URL = "https://open.douyin.com/oauth/access_token/"
DOUYIN_OPENAPI_REFRESH_TOKEN_URL = "https://open.douyin.com/oauth/refresh_token/"
DOUYIN_OPENAPI_DEFAULT_SCOPE = "item.comment"
DOUYIN_OPENAPI_REFRESH_LEEWAY_SECONDS = 3600


class CommentReplyService:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._auto_task: Optional[asyncio.Task] = None
        self._auto_config: Dict[str, Any] = {}
        self._auto_last_result: Optional[Dict[str, Any]] = None
        self._auto_last_error: Optional[str] = None
        self.ensure_schema()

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
            self._ensure_column(conn, "auto_reply_rules", "reply_strategy", "TEXT NOT NULL DEFAULT 'random'")
            self._ensure_column(conn, "auto_reply_rules", "next_reply_index", "INTEGER NOT NULL DEFAULT 0")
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

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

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
    ) -> Dict[str, Any]:
        platform = self._normalize_platform(platform)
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
                    platform, name, keywords, match_mode, reply_template,
                    enabled, auto_reply, priority, reply_strategy, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    platform,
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
        }
        fields: List[str] = []
        values: List[Any] = []
        for key, value in updates.items():
            if key not in allowed or value is None:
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
    ) -> Dict[str, Any]:
        platform = self._normalize_platform(platform)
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
                    platform, name, keywords, match_mode, enabled, auto_delete,
                    priority, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    platform,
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
        allowed = {"name", "keywords", "match_mode", "enabled", "auto_delete", "priority"}
        fields: List[str] = []
        values: List[Any] = []
        for key, value in updates.items():
            if key not in allowed or value is None:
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
        if account_id:
            conditions.append("account_id = ?")
            values.append(account_id)
        if video_id:
            conditions.append("video_id = ?")
            values.append(video_id)
        if status:
            conditions.append("status = ?")
            values.append(status)
        values.append(max(1, min(int(limit), 500)))

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM comment_items
                WHERE {' AND '.join(conditions)}
                ORDER BY COALESCE(comment_time, collected_at) DESC, id DESC
                LIMIT ?
                """,
                values,
            ).fetchall()
        items = [self._format_comment(dict(row)) for row in rows]
        return {"total": len(items), "items": items}

    async def sync_douyin_comments(
        self,
        *,
        account_id: Optional[str] = None,
        video_id: Optional[str] = None,
        limit: int = 20,
        auto_reply: bool = False,
    ) -> Dict[str, Any]:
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
                    )
                    account_results.append(
                        {
                            "account_id": current_id,
                            "account_name": account.get("name") or account.get("original_name") or current_id,
                            "video_count": result.get("video_count", 0),
                            "synced_count": result.get("synced_count", 0),
                            "auto_reply_count": result.get("auto_reply_count", 0),
                            "auto_delete_count": result.get("auto_delete_count", 0),
                        }
                    )
                    synced_items.extend(result.get("items") or [])
                except Exception as exc:  # noqa: BLE001
                    error = str(exc)
                    errors.append({"account_id": current_id, "error": error})
                    logger.warning(f"[CommentReply] sync failed for {current_id}: {error}")

            return {
                "account_id": "all",
                "account_ids": [str(account.get("account_id") or "") for account in accounts],
                "platform": "douyin",
                "account_count": len(accounts),
                "video_count": sum(item.get("video_count", 0) for item in account_results),
                "synced_count": len(synced_items),
                "auto_reply_count": sum(item.get("auto_reply_count", 0) for item in account_results),
                "auto_delete_count": sum(item.get("auto_delete_count", 0) for item in account_results),
                "last_sync_at": now_beijing_iso(),
                "items": synced_items,
                "accounts": account_results,
                "errors": errors,
            }

        return await self._sync_single_douyin_account(
            account_id=str(account_id or "").strip(),
            video_id=video_id,
            limit=limit,
            auto_reply=auto_reply,
        )

    async def _sync_single_douyin_account(
        self,
        *,
        account_id: str,
        video_id: Optional[str] = None,
        limit: int = 20,
        auto_reply: bool = False,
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
                "auto_reply_count": 0,
                "auto_delete_count": 0,
                "last_sync_at": now_beijing_iso(),
                "items": [],
                "message": "No local Douyin videos found. Sync video data first.",
            }

        crawler = await self._build_douyin_crawler(cookie_header)
        synced: List[Dict[str, Any]] = []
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
                delete_rule = self._match_delete_rule("douyin", normalized["comment_text"])
                rule = None if delete_rule else self._match_rule("douyin", normalized["comment_text"])
                if delete_rule:
                    normalized["matched_delete_rule_id"] = delete_rule["id"]
                    normalized["status"] = "delete_pending"
                elif rule:
                    normalized["matched_rule_id"] = rule["id"]
                    normalized["suggested_reply"] = self._render_reply(rule, normalized)
                    normalized["status"] = "suggested"

                saved = self._upsert_comment(normalized)
                if delete_rule and delete_rule.get("auto_delete") and saved.get("status") != "deleted":
                    try:
                        delete_result = await self.delete_comment(saved["id"])
                        if delete_result.get("deleted"):
                            auto_delete_count += 1
                            saved = delete_result.get("comment") or self.get_comment(saved["id"])
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"[CommentReply] auto delete failed: {exc}")
                        saved = self.get_comment(saved["id"])
                    synced.append(saved)
                    continue

                if auto_reply and rule and rule.get("auto_reply") and saved.get("status") != "replied":
                    try:
                        reply_result = await self.reply_to_comment(
                            saved["id"],
                            reply_text=saved.get("suggested_reply") or "",
                            send=True,
                        )
                        if reply_result.get("sent"):
                            auto_reply_count += 1
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"[CommentReply] auto reply failed: {exc}")
                synced.append(saved)

        return {
            "account_id": account_id,
                "platform": "douyin",
                "video_count": len(videos),
                "synced_count": len(synced),
                "auto_reply_count": auto_reply_count,
                "auto_delete_count": auto_delete_count,
                "last_sync_at": now_beijing_iso(),
                "items": synced,
            }

    async def start_auto_reply_worker(
        self,
        *,
        account_id: Optional[str] = None,
        video_id: Optional[str] = None,
        limit: int = 20,
        interval_seconds: int = 300,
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
            "started_at": now_beijing_iso(),
        }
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
        return self.get_auto_reply_status()

    def get_auto_reply_status(self) -> Dict[str, Any]:
        running = bool(self._auto_task and not self._auto_task.done())
        return {
            "running": running,
            "config": self._auto_config if running else self._auto_config,
            "last_result": self._auto_last_result,
            "last_error": self._auto_last_error,
        }

    async def _auto_reply_loop(self) -> None:
        while True:
            try:
                config = dict(self._auto_config)
                self._auto_last_result = await self.sync_douyin_comments(
                    account_id=config["account_id"],
                    video_id=config.get("video_id"),
                    limit=config.get("limit", 20),
                    auto_reply=True,
                )
                self._auto_last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._auto_last_error = str(exc)
                logger.warning(f"[CommentReply] auto worker failed: {exc}")
            await asyncio.sleep(int(self._auto_config.get("interval_seconds") or 300))

    async def reply_to_comment(self, comment_db_id: int, *, reply_text: str, send: bool = True) -> Dict[str, Any]:
        reply_text = (reply_text or "").strip()
        if not reply_text:
            raise ValueError("reply_text cannot be empty")
        comment = self.get_comment(comment_db_id)
        if comment["platform"] != "douyin":
            raise ValueError("only douyin comments are supported in this version")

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

        try:
            response = await self._send_douyin_reply(comment, reply_text)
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
            response = await self._delete_douyin_comment(comment)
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

    def _format_rule(self, row: Dict[str, Any]) -> Dict[str, Any]:
        keywords = row.get("keywords") or "[]"
        try:
            parsed_keywords = json.loads(keywords) if isinstance(keywords, str) else keywords
        except Exception:
            parsed_keywords = []
        row["keywords"] = parsed_keywords if isinstance(parsed_keywords, list) else []
        row["enabled"] = bool(row.get("enabled"))
        row["auto_reply"] = bool(row.get("auto_reply"))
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
        return row

    def _find_account(self, account_id: str, platform: str) -> Dict[str, Any]:
        account = cookie_manager.get_account_by_id(account_id)
        if not account:
            raise ValueError("account not found")
        account_platform = (account.get("platform") or "").strip().lower()
        if account_platform != platform:
            raise ValueError(f"account platform is {account_platform}, expected {platform}")
        return account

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

    def _normalize_douyin_comment(
        self,
        account: Dict[str, Any],
        video: Dict[str, Any],
        comment: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        comment_id = comment.get("cid") or comment.get("comment_id") or comment.get("id")
        text = comment.get("text") or comment.get("content") or ""
        if not comment_id or not str(text).strip():
            return None

        user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
        return {
            "platform": "douyin",
            "account_id": account.get("account_id") or "",
            "account_name": account.get("name") or account.get("original_name") or "",
            "video_id": str(video.get("video_id") or ""),
            "video_title": video.get("title") or "",
            "comment_id": str(comment_id),
            "parent_comment_id": str(comment.get("reply_id") or comment.get("parent_id") or ""),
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
                (comment["platform"], comment["video_id"], comment["comment_id"]),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO comment_items (
                    platform, account_id, account_name, video_id, video_title,
                    comment_id, parent_comment_id, commenter_id, commenter_name,
                    comment_text, like_count, comment_time, collected_at, status,
                    matched_rule_id, matched_delete_rule_id, suggested_reply, raw_data
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(platform, account_id, video_id, comment_id) DO UPDATE SET
                    account_name = excluded.account_name,
                    video_title = excluded.video_title,
                    parent_comment_id = excluded.parent_comment_id,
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
                    comment["account_name"],
                    comment["video_id"],
                    comment["video_title"],
                    comment["comment_id"],
                    comment["parent_comment_id"],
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
                  AND video_id = ?
                  AND comment_id = ?
                  AND (
                    status = 'replied'
                    OR COALESCE(replied_at, '') != ''
                  )
                ORDER BY COALESCE(replied_at, collected_at) DESC, id DESC
                LIMIT 1
                """,
                (comment.get("platform"), comment.get("video_id"), comment.get("comment_id")),
            ).fetchone()
        return self._format_comment(dict(row)) if row else None

    def _match_rule(self, platform: str, text: str) -> Optional[Dict[str, Any]]:
        text = text or ""
        for rule in self.list_rules(platform):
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

    def _match_delete_rule(self, platform: str, text: str) -> Optional[Dict[str, Any]]:
        text = text or ""
        for rule in self.list_delete_rules(platform):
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
        creator_response = await self._send_douyin_creator_ui_reply(comment, reply_text, account)
        if self._is_douyin_reply_success(creator_response):
            return creator_response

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

        launch_kwargs = self._douyin_creator_launch_kwargs()
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(**launch_kwargs)
            context = await browser.new_context(
                storage_state=storage_state,
                ignore_https_errors=True,
                locale="zh-CN",
            )
            page = await context.new_page()
            try:
                await page.goto(
                    "https://creator.douyin.com/creator-micro/interactive/comment",
                    wait_until="commit",
                    timeout=30000,
                )
                await page.wait_for_timeout(12000)
                return await self._send_douyin_creator_browser_api_delete(page, comment)
            finally:
                try:
                    if account.get("cookie_file"):
                        await context.storage_state(path=str(Path(settings.COOKIE_FILES_DIR) / account["cookie_file"]))
                except Exception:
                    pass
                try:
                    await context.close()
                except Exception:
                    pass
                try:
                    await browser.close()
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
            return {
                "provider": "douyin_creator_ui",
                "http_status": 0,
                "error": str(exc),
            }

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

        launch_kwargs = self._douyin_creator_launch_kwargs()
        response_events: List[Dict[str, Any]] = []
        page_text_after = ""
        send_clicked = False
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(**launch_kwargs)
            context = await browser.new_context(
                storage_state=storage_state,
                ignore_https_errors=True,
                locale="zh-CN",
            )
            page = await context.new_page()

            async def on_response(resp: Any) -> None:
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
                        "data": data,
                    }
                )

            page.on("response", on_response)
            try:
                await page.goto(
                    "https://creator.douyin.com/creator-micro/interactive/comment",
                    wait_until="commit",
                    timeout=30000,
                )
                await page.wait_for_timeout(12000)
                browser_api_response = await self._send_douyin_creator_browser_api_reply(page, comment, reply_text)
                if self._is_douyin_reply_success(browser_api_response):
                    return browser_api_response
                await self._select_douyin_creator_comment_video(page, comment)
                comment_block = await self._locate_douyin_creator_comment(page, comment)
                try:
                    existing_text = await comment_block.inner_text(timeout=5000)
                    if reply_text in existing_text and "作者" in existing_text:
                        return {
                            "provider": "douyin_creator_ui",
                            "http_status": 200,
                            "status_code": 0,
                            "reply_method": "creator_ui",
                            "already_replied": True,
                            "message": "creator UI already shows this reply text",
                        }
                except Exception:
                    pass
                await comment_block.locator(".item-M3fSkJ").filter(has_text="回复").click(timeout=10000)
                await page.wait_for_timeout(800)
                editor = comment_block.locator('[contenteditable="true"][placeholder^="回复"]').first
                await editor.click(timeout=10000)
                await page.keyboard.type(reply_text, delay=60)
                await page.wait_for_timeout(500)
                send_buttons = comment_block.locator("text=发送")
                send_count = await send_buttons.count()
                if send_count <= 0:
                    raise ValueError("creator reply send button not found")
                await send_buttons.nth(send_count - 1).click(timeout=10000)
                send_clicked = True
                try:
                    await page.wait_for_timeout(8000)
                except Exception as exc:
                    if self._is_target_closed_error(exc):
                        logger.warning("[CommentReply] creator page closed after reply send click; treat as submitted")
                        return {
                            "provider": "douyin_creator_ui",
                            "http_status": 200,
                            "status_code": 0,
                            "reply_method": "creator_ui",
                            "submitted_after_browser_closed": True,
                            "message": "已点击发送，浏览器随后关闭，按已提交处理",
                        }
                    raise
                try:
                    page_text_after = await page.locator("body").inner_text(timeout=5000)
                except Exception:
                    page_text_after = ""
            finally:
                try:
                    if account.get("cookie_file"):
                        await context.storage_state(path=str(Path(settings.COOKIE_FILES_DIR) / account["cookie_file"]))
                except Exception:
                    pass
                await context.close()
                await browser.close()

        publish_event = self._pick_douyin_creator_publish_event(response_events)
        if publish_event:
            data = publish_event.get("data")
            payload = data if isinstance(data, dict) else {"raw": data}
            payload.setdefault("provider", "douyin_creator_ui")
            payload.setdefault("http_status", publish_event.get("status"))
            payload.setdefault("reply_method", "creator_ui")
            return payload
        if reply_text and reply_text in page_text_after:
            return {
                "provider": "douyin_creator_ui",
                "http_status": 200,
                "status_code": 0,
                "reply_method": "creator_ui",
                "message": "creator UI showed reply text after send",
            }
        return {
            "provider": "douyin_creator_ui",
            "http_status": 0,
            "error": "未捕获到创作者后台回复成功响应，页面也未显示回复内容",
            "send_clicked": send_clicked,
        }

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

    async def _locate_douyin_creator_comment(self, page: Any, comment: Dict[str, Any]) -> Any:
        commenter = str(comment.get("commenter_name") or "").strip()
        text = str(comment.get("comment_text") or "").strip()
        blocks = page.locator(".container-sXKyMs")
        locator = blocks
        if commenter:
            locator = locator.filter(has_text=commenter)
        if text:
            locator = locator.filter(has_text=text)
        count = await locator.count()
        if count <= 0:
            raise ValueError(f"creator comment not found: commenter={commenter}, text={text}")
        return locator.first

    def _pick_douyin_creator_publish_event(self, events: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        for event in reversed(events):
            if "multi_publish" in str(event.get("url") or ""):
                return event
        for event in reversed(events):
            if "comment/reply" in str(event.get("url") or ""):
                return event
        return None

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
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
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
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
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
        if response.get("status_code") == 0 or response.get("error_code") == 0:
            return True
        if response.get("already_replied") or response.get("submitted_after_browser_closed"):
            return True
        if response.get("comment") or response.get("reply"):
            return True
        if isinstance(response.get("comments"), list) and response.get("comments"):
            return True
        return False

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
