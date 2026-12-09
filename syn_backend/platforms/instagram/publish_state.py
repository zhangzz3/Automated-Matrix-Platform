"""Durable Instagram share attempts and confirmation rules."""

from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import sqlite3
import time

from fastapi_app.core.config import settings


PENDING = "pending_confirmation"
LEGACY_UNCONFIRMED = "Instagram 已进入分享步骤，但未确认发布结果"
METRIC_FIELDS = ("play_count", "like_count", "comment_count", "collect_count", "share_count")


@contextmanager
def _connection():
    db = sqlite3.connect(settings.DATABASE_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS instagram_publish_attempts (
                    task_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, material_key TEXT NOT NULL,
                    submitted_at INTEGER NOT NULL, payload TEXT NOT NULL, outcome TEXT,
                    checked_at INTEGER, diagnostic TEXT
                )
            """)
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_instagram_unconfirmed_material
                ON instagram_publish_attempts(account_id, material_key) WHERE outcome IS NULL
            """)
            yield db
    finally:
        db.close()


def _material_key(data):
    if data.get("file_id") is not None and str(data["file_id"]):
        return f"material:{data['file_id']}"
    paths = data.get("image_paths") or [data.get("video_path") or data.get("file_path") or ""]
    names = [str(path).replace("\\", "/").rsplit("/", 1)[-1].casefold() for path in paths]
    return hashlib.sha256(json.dumps(names).encode()).hexdigest()


def get_attempt(task_id):
    if not task_id:
        return None
    with _connection() as db:
        row = db.execute("SELECT * FROM instagram_publish_attempts WHERE task_id = ?", (task_id,)).fetchone()
    if not row:
        return None
    result = dict(row)
    for name in ("payload", "outcome", "diagnostic"):
        result[name] = json.loads(result[name]) if result[name] else None
    return result


def blocking_attempt(data, *, ignore_task_id=""):
    if str(data.get("platform")) != "7" or not data.get("account_id"):
        return None
    with _connection() as db:
        row = db.execute("""
            SELECT task_id FROM instagram_publish_attempts
            WHERE account_id = ? AND material_key = ? AND outcome IS NULL AND task_id <> ?
        """, (str(data["account_id"]), _material_key(data), str(ignore_task_id or ""))).fetchone()
        if not row and data.get("file_id") and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='publish_tasks'"
        ).fetchone():
            row = db.execute("""
                SELECT COALESCE(celery_task_id, task_id) FROM publish_tasks
                WHERE platform = '7' AND account_id = ? AND material_id = ?
                  AND status = 'failed' AND error_message LIKE ?
                LIMIT 1
            """, (str(data["account_id"]), str(data["file_id"]), f"%{LEGACY_UNCONFIRMED}%")).fetchone()
    return row[0] if row else None


def begin_attempt(task_id, data, caption, media_type, media_count, baseline):
    now = int(time.time())
    payload = dict(caption=caption, media_type=media_type, media_count=media_count,
                   baseline=sorted(baseline) if baseline is not None else None)
    with _connection() as db:
        try:
            db.execute("""
                INSERT INTO instagram_publish_attempts(task_id, account_id, material_key, submitted_at, payload, checked_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (task_id, str(data["account_id"]), _material_key(data), now, json.dumps(payload), now + 210))
        except sqlite3.IntegrityError as exc:
            raise RuntimeError("该 Instagram 素材已有提交记录，请先核对原任务") from exc
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='publish_tasks'").fetchone():
            db.execute("""
                UPDATE publish_tasks SET status = 'pending_confirmation'
                WHERE celery_task_id = ? AND status IN ('pending', 'running')
            """, (task_id,))


def mark_checked(task_id, diagnostic=None):
    with _connection() as db:
        db.execute("""
            UPDATE instagram_publish_attempts SET checked_at = ?, diagnostic = COALESCE(?, diagnostic)
            WHERE task_id = ? AND outcome IS NULL
        """, (int(time.time()), json.dumps(diagnostic) if diagnostic else None, task_id))


def claim_check(task_id):
    now = int(time.time())
    with _connection() as db:
        return db.execute("""
            UPDATE instagram_publish_attempts SET checked_at = ?
            WHERE task_id = ? AND outcome IS NULL AND (checked_at IS NULL OR checked_at <= ?)
        """, (now + 40, task_id, now - 10)).rowcount == 1


def finish_attempt(task_id, result):
    with _connection() as db:
        return db.execute("""
            UPDATE instagram_publish_attempts SET checked_at = ?, outcome = ?
            WHERE task_id = ? AND outcome IS NULL
        """, (int(time.time()), json.dumps(result), task_id)).rowcount == 1


def _normalized_caption(value):
    return " ".join(str(value or "").split())


def match_new_post(attempt, videos):
    """Accept only a unique new item with matching publish time, caption and media."""
    payload = attempt["payload"]
    baseline = payload["baseline"]
    caption = _normalized_caption(payload["caption"])
    if baseline is None or not caption:
        return None
    with _connection() as db:
        competing = db.execute("""
            SELECT payload FROM instagram_publish_attempts
            WHERE account_id = ? AND task_id <> ? AND submitted_at BETWEEN ? AND ?
        """, (attempt["account_id"], attempt["task_id"], attempt["submitted_at"] - 180,
              attempt["submitted_at"] + 180)).fetchall()
    for row in competing:
        other = json.loads(row[0])
        if other["media_type"] == payload["media_type"] and _normalized_caption(other["caption"]) == caption:
            return None

    matches = []
    for video in videos:
        raw = video["raw_data"]
        if (video["video_id"] in baseline or raw.get("media_type") != payload["media_type"]
                or raw.get("media_count") != payload["media_count"]
                or _normalized_caption(video.get("title")) != caption or not video.get("publish_date")):
            continue
        timestamp = datetime.fromisoformat(video["publish_date"]).timestamp()
        if attempt["submitted_at"] - 3 <= timestamp <= attempt["submitted_at"] + 180:
            matches.append(video)
    return matches[0] if len(matches) == 1 else None
