"""私信模块的持久化层（SQLite，复用主库连接池）。

表设计
------
``dm_conversations``：一个账号与一个对端的一条会话（账号+对端唯一）
``dm_messages``：会话内的消息（direction = in/out）
``dm_tasks``：一次发送动作的审计记录（四态 + 原因 + 重试次数）

设计参考阿里山：会话与消息分离、发送动作单独留痕（便于统计送达率与失败原因）。
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional

from fastapi_app.core.logger import logger
from fastapi_app.db.session import main_db_pool

SCHEMA = """
CREATE TABLE IF NOT EXISTS dm_conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    peer_key TEXT NOT NULL,
    peer_nickname TEXT,
    peer_avatar TEXT,
    last_preview TEXT,
    last_message_at TEXT,
    unread_count INTEGER NOT NULL DEFAULT 0,
    unread_is_inferred INTEGER NOT NULL DEFAULT 0,
    last_seen_message_id TEXT,
    created_at TEXT,
    updated_at TEXT,
    UNIQUE(account_id, peer_key)
);

CREATE INDEX IF NOT EXISTS idx_dm_conv_account
    ON dm_conversations(account_id, last_message_at DESC);

CREATE TABLE IF NOT EXISTS dm_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL,
    account_id TEXT NOT NULL,
    peer_key TEXT NOT NULL,
    direction TEXT NOT NULL,
    content TEXT NOT NULL,
    platform_message_id TEXT,
    preview_hash TEXT,
    created_at TEXT,
    sent_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_dm_msg_conv
    ON dm_messages(conversation_id, id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_dm_msg_hash
    ON dm_messages(conversation_id, direction, preview_hash)
    WHERE preview_hash IS NOT NULL;

CREATE TABLE IF NOT EXISTS dm_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    peer_key TEXT NOT NULL,
    conversation_id INTEGER,
    content TEXT,
    status TEXT NOT NULL,
    reason TEXT,
    detail TEXT,
    attempt INTEGER NOT NULL DEFAULT 1,
    meta TEXT,
    created_at TEXT,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_dm_task_status
    ON dm_tasks(status, id DESC);
"""

_initialized = False


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def ensure_schema(force: bool = False) -> None:
    global _initialized
    if _initialized and not force:
        return
    with main_db_pool.get_connection() as conn:
        conn.executescript(SCHEMA)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(dm_conversations)").fetchall()}
        if "unread_is_inferred" not in columns:
            conn.execute(
                "ALTER TABLE dm_conversations ADD COLUMN unread_is_inferred INTEGER NOT NULL DEFAULT 0"
            )
        # 平台侧的已读时间戳（微秒）：用于在没有 readindex 响应时推算未读
        if "last_read_ts" not in columns:
            conn.execute(
                "ALTER TABLE dm_conversations ADD COLUMN last_read_ts INTEGER NOT NULL DEFAULT 0"
            )
        if "last_read_platform_conversation" not in columns:
            # Legacy timestamps were not tied to a verified platform thread.
            conn.execute(
                "ALTER TABLE dm_conversations ADD COLUMN last_read_platform_conversation TEXT NOT NULL DEFAULT ''"
            )
        message_columns = {row[1] for row in conn.execute("PRAGMA table_info(dm_messages)").fetchall()}
        if "sent_at" not in message_columns:
            # Older created_at values mixed platform and local sync times; don't copy them.
            conn.execute("ALTER TABLE dm_messages ADD COLUMN sent_at TEXT")
        # 老版本没有维护 last_message_at；先用最后更新时间填充，避免
        # 旧会话全部落到排序末尾。后续真实同步会再写入平台时间。
        conn.execute(
            "UPDATE dm_conversations SET last_message_at=COALESCE(NULLIF(last_message_at,''), updated_at) "
            "WHERE COALESCE(last_message_at,'')=''"
        )
        conn.commit()
    _initialized = True
    logger.info("[DM] schema ready")


def rehome_account(old_account_id: str, new_account_id: str) -> Dict[str, int]:
    """Move DM history from a duplicate account row to its canonical row."""
    old_id = str(old_account_id or "").strip()
    new_id = str(new_account_id or "").strip()
    if not old_id or not new_id or old_id == new_id:
        return {"conversations": 0, "messages": 0, "tasks": 0}

    ensure_schema()
    moved = {"conversations": 0, "messages": 0, "tasks": 0}
    with main_db_pool.get_connection() as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conversation_rows = conn.execute(
            "SELECT id, peer_key FROM dm_conversations WHERE account_id=?",
            (old_id,),
        ).fetchall()
        for old_conversation_id, peer_key in conversation_rows:
            canonical = conn.execute(
                "SELECT id FROM dm_conversations WHERE account_id=? AND peer_key=?",
                (new_id, peer_key),
            ).fetchone()
            if canonical:
                new_conversation_id = int(canonical[0])
                message_rows = conn.execute(
                    "SELECT peer_key, direction, content, platform_message_id, preview_hash, created_at, sent_at "
                    "FROM dm_messages WHERE conversation_id=?",
                    (old_conversation_id,),
                ).fetchall()
                for row in message_rows:
                    inserted = conn.execute(
                        "INSERT OR IGNORE INTO dm_messages "
                        "(conversation_id, account_id, peer_key, direction, content, platform_message_id, preview_hash, created_at, sent_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (new_conversation_id, new_id, *row),
                    )
                    if not inserted.rowcount and row["platform_message_id"] and row["sent_at"]:
                        _backfill_sent_at(
                            conn, new_conversation_id, row["direction"], row["platform_message_id"], row["sent_at"]
                        )
                    moved["messages"] += 1
                conn.execute("DELETE FROM dm_messages WHERE conversation_id=?", (old_conversation_id,))
                conn.execute(
                    "UPDATE dm_tasks SET account_id=?, conversation_id=? WHERE conversation_id=?",
                    (new_id, new_conversation_id, old_conversation_id),
                )
                moved["tasks"] += conn.execute("SELECT changes()").fetchone()[0]
                conn.execute("DELETE FROM dm_conversations WHERE id=?", (old_conversation_id,))
            else:
                conn.execute(
                    "UPDATE dm_conversations SET account_id=? WHERE id=?",
                    (new_id, old_conversation_id),
                )
                conn.execute(
                    "UPDATE dm_messages SET account_id=? WHERE conversation_id=?",
                    (new_id, old_conversation_id),
                )
                conn.execute(
                    "UPDATE dm_tasks SET account_id=? WHERE conversation_id=?",
                    (new_id, old_conversation_id),
                )
                moved["tasks"] += conn.execute("SELECT changes()").fetchone()[0]
            moved["conversations"] += 1

        conn.execute("UPDATE dm_tasks SET account_id=? WHERE account_id=?", (new_id, old_id))
        moved["tasks"] += conn.execute("SELECT changes()").fetchone()[0]
        conn.commit()
    return moved


# ---------------------------------------------------------------- conversations
def upsert_conversation(
    account_id: str,
    peer_key: str,
    *,
    nickname: str = "",
    avatar: str = "",
    preview: str = "",
    last_message_at: str = "",
    unread_count: int = 0,
    last_seen_message_id: Optional[str] = None,
    unread_is_inferred: bool = False,
) -> int:
    """写入或更新会话，返回 conversation_id。"""
    ensure_schema()
    now = _now()
    with main_db_pool.get_connection() as conn:
        row = conn.execute(
            "SELECT id FROM dm_conversations WHERE account_id=? AND peer_key=?",
            (account_id, peer_key),
        ).fetchone()
        if row:
            conv_id = int(row["id"])
            conn.execute(
                """
                UPDATE dm_conversations
                   SET peer_nickname=COALESCE(NULLIF(?,''), peer_nickname),
                       peer_avatar=COALESCE(NULLIF(?,''), peer_avatar),
                       last_preview=COALESCE(NULLIF(?,''), last_preview),
                       last_message_at=COALESCE(NULLIF(?,''), last_message_at),
                       unread_count=?,
                       unread_is_inferred=?,
                       last_seen_message_id=COALESCE(?, last_seen_message_id),
                       updated_at=?
                 WHERE id=?
                """,
                (
                    nickname,
                    avatar,
                    preview,
                    last_message_at,
                    int(unread_count or 0),
                    int(bool(unread_is_inferred and unread_count)),
                    last_seen_message_id,
                    now,
                    conv_id,
                ),
            )
        else:
            cur = conn.execute(
                """
                INSERT INTO dm_conversations
                    (account_id, peer_key, peer_nickname, peer_avatar, last_preview,
                     last_message_at, unread_count, unread_is_inferred, last_seen_message_id, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    account_id,
                    peer_key,
                    nickname,
                    avatar,
                    preview,
                    last_message_at,
                    int(unread_count or 0),
                    int(bool(unread_is_inferred and unread_count)),
                    last_seen_message_id,
                    now,
                    now,
                ),
            )
            conv_id = int(cur.lastrowid)
        conn.commit()
    return conv_id


def list_conversations(
    *,
    account_id: Optional[str] = None,
    unread_only: bool = False,
    keyword: str = "",
    limit: int = 200,
) -> List[Dict[str, Any]]:
    ensure_schema()
    sql = "SELECT * FROM dm_conversations WHERE 1=1"
    params: list[Any] = []
    if account_id:
        sql += " AND account_id=?"
        params.append(account_id)
    if unread_only:
        sql += " AND unread_count > 0"
    if keyword:
        sql += " AND (peer_nickname LIKE ? OR last_preview LIKE ?)"
        like = f"%{keyword}%"
        params.extend([like, like])
    sql += " ORDER BY COALESCE(last_message_at,'') DESC, updated_at DESC LIMIT ?"
    params.append(int(limit))
    with main_db_pool.get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def get_conversation(conversation_id: int) -> Optional[Dict[str, Any]]:
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        row = conn.execute("SELECT * FROM dm_conversations WHERE id=?", (conversation_id,)).fetchone()
    return dict(row) if row else None


def get_conversation_by_peer(account_id: str, peer_key: str) -> Optional[Dict[str, Any]]:
    """按账号和对端查找会话，供后台监控把摘要变化绑定到具体会话。"""
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM dm_conversations WHERE account_id=? AND peer_key=?",
            (str(account_id), str(peer_key)),
        ).fetchone()
    return dict(row) if row else None


def bulk_ingest_conversations(
    account_id: str,
    items: List[Dict[str, Any]],
    *,
    scan_complete: bool = False,
) -> int:
    """一次事务写入整批会话（含预览消息）。

    逐条 commit 会与 UI 轮询抢 SQLite 写锁（``database is locked``），
    因此这里用 ``BEGIN IMMEDIATE`` + 单次 commit，并放宽 busy_timeout。
    返回成功写入的条数。
    """
    ensure_schema()
    if not items:
        return 0
    now = _now()
    written = 0
    with main_db_pool.get_connection() as conn:
        try:
            conn.execute("PRAGMA busy_timeout=15000")
        except Exception:
            pass
        try:
            conn.execute("BEGIN IMMEDIATE")
        except Exception:
            pass  # 已经在事务里时忽略
        try:
            for item in items:
                peer_key = str(item.get("peer_key") or "").strip()
                if not peer_key:
                    continue
                nickname = str(item.get("peer_nickname") or "")
                preview = str(item.get("preview") or "")
                unread = int(item.get("unread_count") or 0)
                row = conn.execute(
                    "SELECT id, last_preview, unread_count, unread_is_inferred FROM dm_conversations "
                    "WHERE account_id=? AND peer_key=?",
                    (account_id, peer_key),
                ).fetchone()
                if row:
                    conv_id = int(row["id"])
                    previous_preview = (row["last_preview"] or "").strip()
                    previous_unread = int(row["unread_count"] or 0)
                    previous_inferred = bool(row["unread_is_inferred"])
                    inferred = previous_inferred
                    preview_changed = bool(preview) and preview != previous_preview
                    if unread > 0:
                        inferred = False  # 平台给了明确未读数
                    elif not preview_changed:
                        # 预览没变化：通常保留已有未读；但如果刚写入的我方
                        # 消息已经成为当前预览，应清除此前推断出的未读。
                        last_out = conn.execute(
                            "SELECT content FROM dm_messages "
                            "WHERE conversation_id=? AND direction='out' ORDER BY id DESC LIMIT 1",
                            (conv_id,),
                        ).fetchone()
                        own_echo = bool(last_out) and (last_out["content"] or "").strip() == preview
                        if own_echo and previous_inferred:
                            unread = 0
                            inferred = False
                        else:
                            unread = previous_unread
                    else:
                        # 预览变了：确认不是我们自己刚发的内容，才算对方新消息
                        last_out = conn.execute(
                            "SELECT content FROM dm_messages "
                            "WHERE conversation_id=? AND direction='out' ORDER BY id DESC LIMIT 1",
                            (conv_id,),
                        ).fetchone()
                        own_echo = bool(last_out) and (last_out["content"] or "").strip() == preview
                        unread = 0 if own_echo else 1
                        inferred = not own_echo
                    conn.execute(
                        """
                        UPDATE dm_conversations
                           SET peer_nickname=COALESCE(NULLIF(?,''), peer_nickname),
                               last_preview=COALESCE(NULLIF(?,''), last_preview),
                               last_message_at=COALESCE(NULLIF(?,''), last_message_at),
                               unread_count=?,
                               unread_is_inferred=?,
                               updated_at=?
                         WHERE id=?
                        """,
                        (nickname, preview, now if preview_changed else "", unread, int(bool(inferred and unread)), now, conv_id),
                    )
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO dm_conversations
                            (account_id, peer_key, peer_nickname, peer_avatar, last_preview,
                            last_message_at, unread_count, unread_is_inferred, created_at, updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?)
                        """,
                        (account_id, peer_key, nickname, "", preview, now if preview else "", unread, 0, now, now),
                    )
                    conv_id = int(cur.lastrowid)
                if preview:
                    try:
                        # 兼容旧版本已经把预览错记为 in 的记录，
                        # 同一段预览已经存在时不再造一条伪消息。
                        existing_preview = conn.execute(
                            "SELECT 1 FROM dm_messages WHERE conversation_id=? AND content=? LIMIT 1",
                            (conv_id, preview),
                        ).fetchone()
                        if not existing_preview:
                            conn.execute(
                                """
                                INSERT INTO dm_messages
                                    (conversation_id, account_id, peer_key, direction,
                                     content, platform_message_id, preview_hash, created_at)
                                VALUES (?,?,?,?,?,?,?,?)
                                """,
                                (
                                    conv_id,
                                    account_id,
                                    peer_key,
                                    # 会话列表只有一段预览，尚不能证明发送方；
                                    # 先记为 unknown，打开会话同步真实气泡后再升级方向。
                                    "unknown",
                                    preview,
                                    "",
                                    _hash(f"preview|{peer_key}|{preview}"),
                                    now,
                                ),
                            )
                    except sqlite3.IntegrityError:
                        pass
                written += 1

            # 只有调用方确认拿到了完整列表时才允许清理旧会话。
            # 普通扫描通常只读取第一页，清理会误删更早的本地会话和消息。
            keep = [str(item.get("peer_key") or "").strip() for item in items if item.get("peer_key")]
            if scan_complete and keep:
                placeholders = ",".join("?" for _ in keep)
                stale = conn.execute(
                    f"SELECT id FROM dm_conversations WHERE account_id=? AND peer_key NOT IN ({placeholders})",
                    [account_id, *keep],
                ).fetchall()
                stale_ids = [int(row["id"]) for row in stale]
                for conv_id in stale_ids:
                    conn.execute("DELETE FROM dm_messages WHERE conversation_id=?", (conv_id,))
                if stale_ids:
                    conn.execute(
                        f"DELETE FROM dm_conversations WHERE id IN ({','.join('?' for _ in stale_ids)})",
                        stale_ids,
                    )

            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
    return written


def _hash(material: str) -> str:
    import hashlib

    return hashlib.sha1(material.encode('utf-8', 'ignore')).hexdigest()[:24]


def _message_match_key(value: str) -> str:
    """用于把本地发送回执与平台回显做稳定匹配。"""
    return "".join(str(value or "").replace("\u200b", "").replace("\ufeff", "").split())


def _backfill_sent_at(
    conn: sqlite3.Connection, conversation_id: int, direction: str, platform_message_id: str, sent_at: str,
) -> None:
    conn.execute(
        """
        UPDATE dm_messages SET sent_at=? WHERE id=(
            SELECT min(id) FROM dm_messages WHERE conversation_id=? AND platform_message_id=?
            HAVING count(*)=1 AND min(direction)=?
        ) AND sent_at IS NULL
        """,
        (sent_at, conversation_id, platform_message_id, direction),
    )


def ingest_messages(
    conversation_id: int,
    account_id: str,
    peer_key: str,
    messages: List[Dict[str, Any]],
) -> int:
    """把一次读取到的会话气泡批量入库。

    去重策略：同一批里完全相同的 `(方向, 内容)` 按**出现序号**区分，
    哈希里带序号，因此：
    - 同一批中用户连发两条相同内容都会保留；
    - 重复同步同一段历史（顺序一致）不会产生重复行。
    """
    ensure_schema()
    if not messages:
        return 0
    written = 0
    now = _now()

    # 没有稳定消息 ID 时，按 (方向, 内容) 做**多重集对账**：
    # 库里已有的同内容条数与本批的同内容条数比较，只补差额。
    # 这样「第一次 A/B/C，第二次 B/C/D」只会补 D，不会重复 B/C。
    ordered: List[tuple[str, str, str, Optional[str]]] = []
    for item in messages:
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        ordered.append(
            (
                str(item.get("direction") or "unknown"),
                content[:2000],
                str(item.get("platform_message_id") or "").strip(),
                item.get("sent_at") or None,
            )
        )
    if not ordered:
        return 0

    with main_db_pool.get_connection() as conn:
        try:
            conn.execute("PRAGMA busy_timeout=15000")
        except Exception:
            pass
        try:
            conn.execute("BEGIN IMMEDIATE")
        except Exception:
            pass
        try:
            existing_rows = conn.execute(
                "SELECT direction, content, COUNT(*) AS n FROM dm_messages "
                "WHERE conversation_id=? GROUP BY direction, content",
                (conversation_id,),
            ).fetchall()
            existing = {(row["direction"], row["content"]): int(row["n"]) for row in existing_rows}
            existing_platform_ids = {
                str(row["platform_message_id"] or "").strip()
                for row in conn.execute(
                    "SELECT platform_message_id FROM dm_messages "
                    "WHERE conversation_id=? AND platform_message_id IS NOT NULL "
                    "AND platform_message_id <> ''",
                    (conversation_id,),
                ).fetchall()
            }

            seen_in_batch: Dict[tuple[str, str], int] = {}
            seen_platform_ids: set[str] = set()
            for direction, content, platform_message_id, sent_at in ordered:
                if platform_message_id in existing_platform_ids:
                    if sent_at:
                        _backfill_sent_at(conn, conversation_id, direction, platform_message_id, sent_at)
                    continue
                if platform_message_id in seen_platform_ids:
                    continue
                if platform_message_id:
                    seen_platform_ids.add(platform_message_id)
                # bulk_ingest_conversations 写入的预览只是临时占位。
                # 真实气泡出现后，优先把同内容的 unknown 行升级为真实方向，
                # 避免 UI 同时出现一条伪 incoming 和一条真实消息。
                if direction in {"in", "out"}:
                    provisional = conn.execute(
                        "SELECT id FROM dm_messages "
                        "WHERE conversation_id=? AND direction='unknown' AND content=? "
                        "AND preview_hash=? "
                        "ORDER BY id ASC LIMIT 1",
                        (conversation_id, content, _hash(f"preview|{peer_key}|{content}")),
                    ).fetchone()
                    if provisional:
                        conn.execute(
                            "UPDATE dm_messages SET direction=?, platform_message_id=?, "
                            "preview_hash=?, sent_at=? WHERE id=?",
                            (
                                direction,
                                platform_message_id,
                                _hash(f"{account_id}|{peer_key}|resolved|{direction}|{content}|{provisional['id']}"),
                                sent_at if platform_message_id else None,
                                int(provisional["id"]),
                            ),
                        )
                        continue
                # 发送接口会先落一条本地 out 记录，随后同步线程又会读到平台回显。
                # 抖音部分页面不给消息 ID，此时按规范化文本合并最近的待确认记录，
                # 避免同一条消息在界面显示两次。只处理没有平台 ID 的本地记录，
                # 并限制在最近 10 分钟内，保留用户连续发送相同内容的能力。
                if direction == "out" and not platform_message_id:
                    local_key = _message_match_key(content)
                    pending = conn.execute(
                        "SELECT id, content FROM dm_messages WHERE conversation_id=? "
                        "AND direction='out' AND (platform_message_id IS NULL OR platform_message_id='') "
                        "AND created_at >= datetime('now','-10 minutes') ORDER BY id DESC",
                        (conversation_id,),
                    ).fetchall()
                    matched = next(
                        (row for row in pending if _message_match_key(row["content"]) == local_key),
                        None,
                    )
                    if matched:
                        # Text-only reconciliation is not evidence of the message's send time.
                        continue
                if platform_message_id:
                    digest = _hash(f"{account_id}|{peer_key}|pm|{platform_message_id}")
                else:
                    key = (direction, content)
                    seen_in_batch[key] = seen_in_batch.get(key, 0) + 1
                    already = existing.get(key, 0)
                    if seen_in_batch[key] <= already:
                        continue  # 库里存量已经覆盖这一条
                    digest = _hash(f"{peer_key}|{direction}|{content}|{already + seen_in_batch[key]}")
                try:
                    conn.execute(
                        """
                        INSERT INTO dm_messages
                            (conversation_id, account_id, peer_key, direction,
                             content, platform_message_id, preview_hash, created_at, sent_at)
                        VALUES (?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            conversation_id,
                            account_id,
                            peer_key,
                            direction,
                            content,
                            platform_message_id,
                            digest,
                            now,
                            sent_at,
                        ),
                    )
                    written += 1
                except sqlite3.IntegrityError:
                    continue
            # Conversation ordering uses the existing local activity clock; a
            # timestamp-only backfill isn't new activity and must not bump it.
            if written:
                conn.execute(
                    "UPDATE dm_conversations SET last_preview=COALESCE(NULLIF(?,''), last_preview), "
                    "last_message_at=COALESCE(NULLIF(?,''), last_message_at), updated_at=? WHERE id=?",
                    (ordered[-1][1], now, now, conversation_id),
                )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
    return written


def mark_read(conversation_id: int) -> None:
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        conn.execute(
            "UPDATE dm_conversations SET unread_count=0, unread_is_inferred=0, updated_at=? WHERE id=?",
            (_now(), conversation_id),
        )
        conn.commit()


def get_last_read_ts(conversation_id: int, platform_conversation: str) -> int:
    """读取该会话的平台侧已读时间戳（微秒），未知返回 0。"""
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        row = conn.execute(
            "SELECT last_read_ts FROM dm_conversations WHERE id=? AND last_read_platform_conversation=?",
            (conversation_id, platform_conversation),
        ).fetchone()
    try:
        return int(row["last_read_ts"] or 0) if row else 0
    except Exception:
        return 0


def set_last_read_ts(conversation_id: int, timestamp: int, platform_conversation: str) -> None:
    """Advance a verified thread cursor, replacing unbound legacy values."""
    value = int(timestamp or 0)
    if value <= 0 or not platform_conversation:
        return
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        conn.execute(
            """UPDATE dm_conversations
               SET last_read_ts=CASE WHEN last_read_platform_conversation=?
                                     THEN MAX(COALESCE(last_read_ts,0), ?) ELSE ? END,
                   last_read_platform_conversation=?
               WHERE id=?""",
            (platform_conversation, value, value, platform_conversation, conversation_id),
        )
        conn.commit()


def set_unread(conversation_id: int, count: int, *, inferred: bool = False) -> None:
    """写入未读数。

    ``inferred=True`` 表示由预览变化推断（只是“有新消息”），
    ``False`` 表示来自接口/时间戳的精确条数。
    """
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        conn.execute(
            "UPDATE dm_conversations SET unread_count=?, unread_is_inferred=?, updated_at=? "
            "WHERE id=?",
            (max(0, int(count or 0)), 1 if inferred else 0, _now(), conversation_id),
        )
        conn.commit()


def reset_unread(account_id: str) -> None:
    """扫描前把这个账号的未读全部清零，避免上一次的旧角标被重复累计。"""
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        conn.execute(
            "UPDATE dm_conversations SET unread_count=0, unread_is_inferred=0, updated_at=? WHERE account_id=?",
            (_now(), account_id),
        )
        conn.commit()


def count_unread(account_id: Optional[str] = None) -> int:
    ensure_schema()
    sql = "SELECT COALESCE(SUM(unread_count),0) AS total FROM dm_conversations"
    params: list[Any] = []
    if account_id:
        sql += " WHERE account_id=?"
        params.append(account_id)
    with main_db_pool.get_connection() as conn:
        row = conn.execute(sql, params).fetchone()
    return int(row["total"] if row else 0)


# --------------------------------------------------------------------- messages
def add_message(
    conversation_id: int,
    account_id: str,
    peer_key: str,
    direction: str,
    content: str,
    *,
    platform_message_id: str = "",
    preview_hash: Optional[str] = None,
) -> Optional[int]:
    """写入一条消息；preview_hash 命中唯一索引时视为重复，返回 None。"""
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        try:
            cur = conn.execute(
                """
                INSERT INTO dm_messages
                    (conversation_id, account_id, peer_key, direction, content,
                     platform_message_id, preview_hash, created_at)
                VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    conversation_id,
                    account_id,
                    peer_key,
                    direction,
                    content,
                    platform_message_id,
                    preview_hash,
                    _now(),
                ),
            )
            conn.execute(
                "UPDATE dm_conversations SET last_preview=COALESCE(NULLIF(?,''), last_preview), "
                "last_message_at=?, updated_at=? WHERE id=?",
                (content, _now(), _now(), conversation_id),
            )
            conn.commit()
            return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            return None


def list_messages(conversation_id: int, limit: int = 100) -> List[Dict[str, Any]]:
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM dm_messages WHERE conversation_id=? ORDER BY id DESC LIMIT ?",
            (conversation_id, int(limit)),
        ).fetchall()
    return [dict(row) for row in reversed(rows)]


# ------------------------------------------------------------------------ tasks
def create_task(account_id: str, peer_key: str, content: str, *, conversation_id: Optional[int] = None) -> int:
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO dm_tasks
                (account_id, peer_key, conversation_id, content, status, attempt, created_at)
            VALUES (?,?,?,?,?,?,?)
            """,
            (account_id, peer_key, conversation_id, content, "pending", 1, _now()),
        )
        conn.commit()
        return int(cur.lastrowid)


def finish_task(task_id: int, status: str, *, reason: str = "", detail: str = "", meta: Optional[Dict[str, Any]] = None) -> None:
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        conn.execute(
            """
            UPDATE dm_tasks
               SET status=?, reason=?, detail=?, meta=?, finished_at=?
             WHERE id=?
            """,
            (status, reason, detail, json.dumps(meta or {}, ensure_ascii=False), _now(), task_id),
        )
        conn.commit()


def list_tasks(*, account_id: Optional[str] = None, status: str = "", limit: int = 100) -> List[Dict[str, Any]]:
    ensure_schema()
    sql = "SELECT * FROM dm_tasks WHERE 1=1"
    params: list[Any] = []
    if account_id:
        sql += " AND account_id=?"
        params.append(account_id)
    if status:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(int(limit))
    with main_db_pool.get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def count_tasks_by_status(account_id: Optional[str] = None) -> Dict[str, int]:
    ensure_schema()
    sql = "SELECT status, COUNT(*) AS n FROM dm_tasks"
    params: list[Any] = []
    if account_id:
        sql += " WHERE account_id=?"
        params.append(account_id)
    sql += " GROUP BY status"
    with main_db_pool.get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return {str(row["status"]): int(row["n"]) for row in rows}


def iter_accounts_with_conversations() -> Iterable[str]:
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        rows = conn.execute("SELECT DISTINCT account_id FROM dm_conversations").fetchall()
    return [str(row["account_id"]) for row in rows]
