from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi_app.core.config import settings
from fastapi_app.core.logger import logger
from fastapi_app.core.timezone_utils import now_beijing, now_beijing_iso


DB_PATH = Path(settings.DATABASE_PATH)
PENDING_PATH = Path(settings.DATA_DIR) / "db" / "douyin_comment_lifecycle_pending.jsonl"


class DouyinCommentLifecycleService:
    def __init__(
        self,
        db_path: Path = DB_PATH,
        pending_path: Optional[Path] = None,
        *,
        replay_pending: bool = True,
    ) -> None:
        self.db_path = Path(db_path)
        self.pending_path = Path(pending_path or PENDING_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.pending_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.ensure_schema()
        recovered = self.recover_stale_deleting()
        if recovered:
            logger.warning(
                f"[DouyinCommentLifecycle] recovered stale deleting records count={recovered}"
            )
        if replay_pending:
            try:
                replayed = self.replay_pending()
                if replayed:
                    logger.info(
                        f"[DouyinCommentLifecycle] replayed pending publish records count={replayed}"
                    )
            except Exception as exc:
                logger.warning(f"[DouyinCommentLifecycle] pending replay failed: {exc}")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def ensure_schema(self) -> None:
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS douyin_outbound_comments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL,
                    account_uid TEXT,
                    account_sec_uid TEXT,
                    account_unique_id TEXT,
                    cid TEXT NOT NULL,
                    aweme_id TEXT NOT NULL,
                    video_url TEXT NOT NULL,
                    original_page_url TEXT,
                    text TEXT NOT NULL,
                    douyin_create_time INTEGER,
                    comment_type TEXT NOT NULL DEFAULT 'comment',
                    reply_id TEXT,
                    reply_to_reply_id TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    warmup_record_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    deleted_at TEXT,
                    last_error TEXT,
                    UNIQUE(account_id, cid)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_douyin_outbound_comments_account_status
                ON douyin_outbound_comments(account_id, status, created_at DESC)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_douyin_outbound_comments_aweme
                ON douyin_outbound_comments(aweme_id, created_at DESC)
                """
            )
            conn.commit()

    def persist_published_comment(self, record: Dict[str, Any]) -> Dict[str, Any]:
        normalized = self._normalize_record(record)
        try:
            stored = self._insert_record(normalized)
            return {"storage": "database", "record": stored}
        except Exception as exc:
            pending_event = {
                "event_type": "douyin_comment_published",
                "queued_at": now_beijing_iso(),
                "record": normalized,
                "last_error": str(exc),
            }
            self._append_pending(pending_event)
            logger.error(
                "[DouyinCommentLifecycle] database persist failed; queued pending record "
                f"account_id={normalized['account_id']} aweme_id={normalized['aweme_id']} "
                f"cid={normalized['cid']} error={exc}"
            )
            return {
                "storage": "pending",
                "record": normalized,
                "error": str(exc),
            }

    def replay_pending(self) -> int:
        with self._lock:
            if not self.pending_path.exists():
                return 0

            lines = self.pending_path.read_text(encoding="utf-8").splitlines()
            remaining = []
            replayed = 0
            for line in lines:
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                    record = self._normalize_record(event.get("record") or {})
                    self._insert_record(record)
                    replayed += 1
                except Exception:
                    remaining.append(line)

            if remaining:
                temp_path = self.pending_path.with_suffix(self.pending_path.suffix + ".tmp")
                temp_path.write_text("\n".join(remaining) + "\n", encoding="utf-8")
                os.replace(temp_path, self.pending_path)
            else:
                self.pending_path.unlink(missing_ok=True)
            return replayed

    def get_comment(self, account_id: str, cid: str) -> Optional[Dict[str, Any]]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT * FROM douyin_outbound_comments
                WHERE account_id = ? AND cid = ?
                """,
                (str(account_id), str(cid)),
            ).fetchone()
        return dict(row) if row else None

    def get_comment_by_id(self, comment_id: int) -> Optional[Dict[str, Any]]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM douyin_outbound_comments WHERE id = ?",
                (int(comment_id),),
            ).fetchone()
        return dict(row) if row else None

    def list_comments(
        self,
        *,
        account_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        clauses = []
        params: list[Any] = []
        if account_id:
            clauses.append("account_id = ?")
            params.append(str(account_id))
        if status:
            clauses.append("status = ?")
            params.append(str(status))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        bounded_limit = max(1, min(int(limit), 500))
        with closing(self._connect()) as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM douyin_outbound_comments {where}",
                    params,
                ).fetchone()[0]
                or 0
            )
            rows = conn.execute(
                f"""
                SELECT * FROM douyin_outbound_comments
                {where}
                ORDER BY id DESC
                LIMIT ?
                """,
                (*params, bounded_limit),
            ).fetchall()
        return {"total": total, "items": [dict(row) for row in rows]}

    def mark_deleting(self, comment_id: int) -> Optional[Dict[str, Any]]:
        now = now_beijing_iso()
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE douyin_outbound_comments
                SET status = 'deleting', updated_at = ?, last_error = NULL
                WHERE id = ? AND status IN ('active', 'delete_failed')
                """,
                (now, int(comment_id)),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM douyin_outbound_comments WHERE id = ?",
                (int(comment_id),),
            ).fetchone()
        return dict(row) if row else None

    def mark_deleted(self, comment_id: int) -> Optional[Dict[str, Any]]:
        now = now_beijing_iso()
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE douyin_outbound_comments
                SET status = 'deleted', deleted_at = ?, updated_at = ?, last_error = NULL
                WHERE id = ?
                """,
                (now, now, int(comment_id)),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM douyin_outbound_comments WHERE id = ?",
                (int(comment_id),),
            ).fetchone()
        return dict(row) if row else None

    def mark_delete_failed(self, comment_id: int, error: str) -> Optional[Dict[str, Any]]:
        now = now_beijing_iso()
        safe_error = str(error or "delete failed")[:2000]
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE douyin_outbound_comments
                SET status = 'delete_failed', updated_at = ?, last_error = ?
                WHERE id = ?
                """,
                (now, safe_error, int(comment_id)),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM douyin_outbound_comments WHERE id = ?",
                (int(comment_id),),
            ).fetchone()
        return dict(row) if row else None

    def recover_stale_deleting(self, older_than_minutes: int = 15) -> int:
        cutoff = (now_beijing() - timedelta(minutes=max(1, older_than_minutes))).isoformat()
        now = now_beijing_iso()
        with self._lock, closing(self._connect()) as conn:
            cursor = conn.execute(
                """
                UPDATE douyin_outbound_comments
                SET status = 'delete_failed', updated_at = ?,
                    last_error = '上次删除任务异常中断，可重新尝试'
                WHERE status = 'deleting' AND updated_at < ?
                """,
                (now, cutoff),
            )
            conn.commit()
            return int(cursor.rowcount or 0)

    def _insert_record(self, record: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO douyin_outbound_comments (
                    account_id,
                    account_uid,
                    account_sec_uid,
                    account_unique_id,
                    cid,
                    aweme_id,
                    video_url,
                    original_page_url,
                    text,
                    douyin_create_time,
                    comment_type,
                    reply_id,
                    reply_to_reply_id,
                    status,
                    warmup_record_id,
                    created_at,
                    updated_at,
                    deleted_at,
                    last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, cid) DO UPDATE SET
                    account_uid = COALESCE(excluded.account_uid, account_uid),
                    account_sec_uid = COALESCE(excluded.account_sec_uid, account_sec_uid),
                    account_unique_id = COALESCE(excluded.account_unique_id, account_unique_id),
                    aweme_id = excluded.aweme_id,
                    video_url = excluded.video_url,
                    original_page_url = COALESCE(excluded.original_page_url, original_page_url),
                    text = excluded.text,
                    douyin_create_time = COALESCE(excluded.douyin_create_time, douyin_create_time),
                    comment_type = excluded.comment_type,
                    reply_id = COALESCE(excluded.reply_id, reply_id),
                    reply_to_reply_id = COALESCE(excluded.reply_to_reply_id, reply_to_reply_id),
                    warmup_record_id = COALESCE(excluded.warmup_record_id, warmup_record_id),
                    updated_at = excluded.updated_at,
                    last_error = NULL
                """,
                (
                    record["account_id"],
                    record.get("account_uid"),
                    record.get("account_sec_uid"),
                    record.get("account_unique_id"),
                    record["cid"],
                    record["aweme_id"],
                    record["video_url"],
                    record.get("original_page_url"),
                    record["text"],
                    record.get("douyin_create_time"),
                    record["comment_type"],
                    record.get("reply_id"),
                    record.get("reply_to_reply_id"),
                    record["status"],
                    record.get("warmup_record_id"),
                    record["created_at"],
                    record["updated_at"],
                    record.get("deleted_at"),
                    record.get("last_error"),
                ),
            )
            conn.commit()
            row = conn.execute(
                """
                SELECT * FROM douyin_outbound_comments
                WHERE account_id = ? AND cid = ?
                """,
                (record["account_id"], record["cid"]),
            ).fetchone()
        if not row:
            raise RuntimeError("persisted Douyin comment record could not be reloaded")
        return dict(row)

    def _append_pending(self, event: Dict[str, Any]) -> None:
        payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        with self._lock, self.pending_path.open("a", encoding="utf-8") as handle:
            handle.write(payload + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _normalize_record(self, record: Dict[str, Any]) -> Dict[str, Any]:
        account_id = str(record.get("account_id") or "").strip()
        cid = str(record.get("cid") or "").strip()
        aweme_id = str(record.get("aweme_id") or "").strip()
        text = str(record.get("text") or "")
        if not account_id:
            raise ValueError("account_id is required")
        if not cid:
            raise ValueError("cid is required")
        if not aweme_id:
            raise ValueError("aweme_id is required")

        now = now_beijing_iso()
        create_time = record.get("douyin_create_time")
        try:
            create_time = int(create_time) if create_time not in (None, "") else None
        except (TypeError, ValueError):
            create_time = None

        return {
            "account_id": account_id,
            "account_uid": self._optional_text(record.get("account_uid")),
            "account_sec_uid": self._optional_text(record.get("account_sec_uid")),
            "account_unique_id": self._optional_text(record.get("account_unique_id")),
            "cid": cid,
            "aweme_id": aweme_id,
            "video_url": str(
                record.get("video_url") or f"https://www.douyin.com/video/{aweme_id}"
            ),
            "original_page_url": self._optional_text(record.get("original_page_url")),
            "text": text,
            "douyin_create_time": create_time,
            "comment_type": str(record.get("comment_type") or "comment"),
            "reply_id": self._optional_text(record.get("reply_id")),
            "reply_to_reply_id": self._optional_text(record.get("reply_to_reply_id")),
            "status": str(record.get("status") or "active"),
            "warmup_record_id": self._optional_text(record.get("warmup_record_id")),
            "created_at": str(record.get("created_at") or now),
            "updated_at": now,
            "deleted_at": self._optional_text(record.get("deleted_at")),
            "last_error": self._optional_text(record.get("last_error")),
        }

    @staticmethod
    def _optional_text(value: Any) -> Optional[str]:
        if value in (None, ""):
            return None
        return str(value)


douyin_comment_lifecycle_service = DouyinCommentLifecycleService()
