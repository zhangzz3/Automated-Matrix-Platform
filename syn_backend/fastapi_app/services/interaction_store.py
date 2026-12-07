"""统一互动任务、事件、动作队列和线索的 SQLite 持久化层。

这一层只保存平台无关的业务事实，不负责打开浏览器或执行平台动作。
具体执行仍由 DM、评论和其它平台服务拥有。
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from fastapi_app.db.session import main_db_pool


SCHEMA = """
CREATE TABLE IF NOT EXISTS interaction_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'douyin',
    account_scope_json TEXT NOT NULL DEFAULT '[]',
    triggers_json TEXT NOT NULL DEFAULT '["dm"]',
    filters_json TEXT NOT NULL DEFAULT '{}',
    actions_json TEXT NOT NULL DEFAULT '[]',
    agent_id INTEGER,
    enabled INTEGER NOT NULL DEFAULT 0,
    interval_seconds INTEGER NOT NULL DEFAULT 0,
    daily_limit INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_interaction_tasks_enabled
    ON interaction_tasks(platform, enabled, updated_at DESC);

CREATE TABLE IF NOT EXISTS ai_agents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    identity TEXT NOT NULL DEFAULT '',
    profession TEXT NOT NULL DEFAULT '',
    industry TEXT NOT NULL DEFAULT '',
    target_customer TEXT NOT NULL DEFAULT '',
    tone TEXT NOT NULL DEFAULT '',
    system_prompt TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_agent_bindings (
    agent_id INTEGER NOT NULL,
    account_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(agent_id, account_id)
);

CREATE INDEX IF NOT EXISTS idx_ai_agent_bindings_account
    ON ai_agent_bindings(account_id, agent_id);

CREATE TABLE IF NOT EXISTS interaction_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER,
    platform TEXT NOT NULL,
    event_type TEXT NOT NULL,
    account_id TEXT NOT NULL,
    conversation_id INTEGER,
    peer_key TEXT,
    source_id TEXT,
    user_key TEXT,
    content TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    occurred_at TEXT,
    dedupe_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_interaction_events_account
    ON interaction_events(account_id, event_type, id DESC);

CREATE TABLE IF NOT EXISTS interaction_action_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER,
    event_id INTEGER,
    action_type TEXT NOT NULL,
    action_key TEXT NOT NULL DEFAULT '',
    use_agent INTEGER NOT NULL DEFAULT 0,
    account_id TEXT NOT NULL,
    conversation_id INTEGER,
    peer_key TEXT,
    content TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    result_json TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    scheduled_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(event_id, action_key)
);

CREATE INDEX IF NOT EXISTS idx_interaction_jobs_status
    ON interaction_action_jobs(status, scheduled_at, id);

CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    owner_account_id TEXT NOT NULL,
    target_user_key TEXT NOT NULL,
    peer_key TEXT,
    nickname TEXT,
    source TEXT,
    source_id TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    tags_json TEXT NOT NULL DEFAULT '[]',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_contact_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(platform, owner_account_id, target_user_key)
);

CREATE INDEX IF NOT EXISTS idx_leads_owner_status
    ON leads(owner_account_id, status, last_seen_at DESC);

CREATE TABLE IF NOT EXISTS lead_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    source_id TEXT,
    content TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS interaction_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER,
    channel TEXT NOT NULL DEFAULT 'inbox',
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    read_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_interaction_notifications_unread
    ON interaction_notifications(read_at, id DESC);

CREATE TABLE IF NOT EXISTS interaction_monitor_config (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    enabled INTEGER NOT NULL DEFAULT 0,
    poll_seconds INTEGER NOT NULL DEFAULT 30,
    account_limit INTEGER NOT NULL DEFAULT 2,
    conversation_limit INTEGER NOT NULL DEFAULT 20,
    updated_at TEXT NOT NULL
);
"""

_initialized = False


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _json(value: Any, default: Any) -> str:
    try:
        return json.dumps(value if value is not None else default, ensure_ascii=False)
    except (TypeError, ValueError):
        return json.dumps(default, ensure_ascii=False)


def _loads(value: Any, default: Any) -> Any:
    try:
        parsed = json.loads(str(value or ""))
        return parsed
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


def ensure_schema(force: bool = False) -> None:
    global _initialized
    if _initialized and not force:
        return
    now = _now()
    with main_db_pool.get_connection() as conn:
        conn.executescript(SCHEMA)
        task_columns = {row[1] for row in conn.execute("PRAGMA table_info(interaction_tasks)").fetchall()}
        if "agent_id" not in task_columns:
            conn.execute("ALTER TABLE interaction_tasks ADD COLUMN agent_id INTEGER")
        job_columns = {row[1] for row in conn.execute("PRAGMA table_info(interaction_action_jobs)").fetchall()}
        if "action_key" not in job_columns:
            conn.execute("ALTER TABLE interaction_action_jobs ADD COLUMN action_key TEXT NOT NULL DEFAULT ''")
        if "use_agent" not in job_columns:
            conn.execute("ALTER TABLE interaction_action_jobs ADD COLUMN use_agent INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            "INSERT OR IGNORE INTO interaction_monitor_config "
            "(id, enabled, poll_seconds, account_limit, conversation_limit, updated_at) "
            "VALUES (1, 0, 30, 2, 20, ?)",
            (now,),
        )
        conn.commit()
    _initialized = True


def create_task(
    *,
    name: str,
    platform: str = "douyin",
    account_scope: Optional[Iterable[str]] = None,
    triggers: Optional[Iterable[str]] = None,
    filters: Optional[Dict[str, Any]] = None,
    actions: Optional[Iterable[Dict[str, Any]]] = None,
    agent_id: Optional[int] = None,
    enabled: bool = False,
    interval_seconds: int = 0,
    daily_limit: int = 0,
) -> Dict[str, Any]:
    ensure_schema()
    now = _now()
    with main_db_pool.get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO interaction_tasks
            (name, platform, account_scope_json, triggers_json, filters_json,
             actions_json, agent_id, enabled, interval_seconds, daily_limit, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(name).strip() or "互动任务",
                str(platform or "douyin").strip().lower(),
                _json(list(account_scope or []), []),
                _json(list(triggers or ["dm"]), ["dm"]),
                _json(filters or {}, {}),
                _json(list(actions or []), []),
                int(agent_id) if agent_id else None,
                int(bool(enabled)),
                max(0, int(interval_seconds or 0)),
                max(0, int(daily_limit or 0)),
                now,
                now,
            ),
        )
        conn.commit()
        task_id = int(cur.lastrowid)
    return get_task(task_id) or {}


def update_task(task_id: int, **updates: Any) -> Dict[str, Any]:
    ensure_schema()
    allowed = {
        "name", "platform", "account_scope", "triggers", "filters", "actions", "agent_id",
        "enabled", "interval_seconds", "daily_limit",
    }
    fields: List[str] = []
    values: List[Any] = []
    for key, value in updates.items():
        if key not in allowed:
            continue
        column = {
            "account_scope": "account_scope_json",
            "triggers": "triggers_json",
            "filters": "filters_json",
            "actions": "actions_json",
        }.get(key, key)
        fields.append(f"{column}=?")
        if key in {"account_scope", "triggers", "actions"}:
            values.append(_json(value or [], []))
        elif key == "filters":
            values.append(_json(value or {}, {}))
        elif key == "enabled":
            values.append(int(bool(value)))
        elif key in {"interval_seconds", "daily_limit"}:
            values.append(max(0, int(value or 0)))
        elif key == "agent_id":
            values.append(int(value) if value else None)
        else:
            values.append(str(value or "").strip())
    if fields:
        fields.append("updated_at=?")
        values.append(_now())
        values.append(int(task_id))
        with main_db_pool.get_connection() as conn:
            conn.execute(f"UPDATE interaction_tasks SET {', '.join(fields)} WHERE id=?", values)
            conn.commit()
    return get_task(task_id) or {}


def _decode_task(row: Any) -> Dict[str, Any]:
    item = dict(row)
    item["account_scope"] = _loads(item.pop("account_scope_json", "[]"), [])
    item["triggers"] = _loads(item.pop("triggers_json", "[]"), [])
    item["filters"] = _loads(item.pop("filters_json", "{}"), {})
    item["actions"] = _loads(item.pop("actions_json", "[]"), [])
    item["agent_id"] = int(item["agent_id"]) if item.get("agent_id") else None
    item["enabled"] = bool(item.get("enabled"))
    return item


def get_task(task_id: int) -> Optional[Dict[str, Any]]:
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        row = conn.execute("SELECT * FROM interaction_tasks WHERE id=?", (int(task_id),)).fetchone()
    return _decode_task(row) if row else None


def list_tasks(*, enabled: Optional[bool] = None, platform: str = "", limit: int = 200) -> List[Dict[str, Any]]:
    ensure_schema()
    sql = "SELECT * FROM interaction_tasks WHERE 1=1"
    params: List[Any] = []
    if enabled is not None:
        sql += " AND enabled=?"
        params.append(int(bool(enabled)))
    if platform:
        sql += " AND platform=?"
        params.append(str(platform).strip().lower())
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(500, int(limit))))
    with main_db_pool.get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_decode_task(row) for row in rows]


def enabled_tasks_for_event(*, platform: str, account_id: str, event_type: str) -> List[Dict[str, Any]]:
    tasks = list_tasks(enabled=True, platform=platform, limit=500)
    result: List[Dict[str, Any]] = []
    for task in tasks:
        scope = {str(item).strip() for item in task.get("account_scope") or [] if str(item).strip()}
        triggers = {str(item).strip().lower() for item in task.get("triggers") or []}
        if scope and str(account_id) not in scope:
            continue
        if str(event_type).strip().lower() not in triggers:
            continue
        result.append(task)
    return result


def create_agent(
    *, name: str, identity: str = "", profession: str = "", industry: str = "",
    target_customer: str = "", tone: str = "", system_prompt: str = "", enabled: bool = True,
) -> Dict[str, Any]:
    ensure_schema()
    now = _now()
    with main_db_pool.get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO ai_agents
            (name, identity, profession, industry, target_customer, tone, system_prompt, enabled, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (str(name).strip() or "AI 智能体", identity, profession, industry, target_customer, tone, system_prompt, int(bool(enabled)), now, now),
        )
        conn.commit()
        agent_id = int(cur.lastrowid)
    return get_agent(agent_id) or {}


def _decode_agent(row: Any) -> Dict[str, Any]:
    item = dict(row)
    item["enabled"] = bool(item.get("enabled"))
    with main_db_pool.get_connection() as conn:
        rows = conn.execute(
            "SELECT account_id FROM ai_agent_bindings WHERE agent_id=? ORDER BY account_id",
            (int(item["id"]),),
        ).fetchall()
    item["account_ids"] = [str(row[0]) for row in rows]
    return item


def get_agent(agent_id: int) -> Optional[Dict[str, Any]]:
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        row = conn.execute("SELECT * FROM ai_agents WHERE id=?", (int(agent_id),)).fetchone()
    return _decode_agent(row) if row else None


def get_event(event_id: int) -> Optional[Dict[str, Any]]:
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        row = conn.execute("SELECT * FROM interaction_events WHERE id=?", (int(event_id),)).fetchone()
    if not row:
        return None
    item = dict(row)
    item["payload"] = _loads(item.pop("payload_json", "{}"), {})
    return item


def list_agents(*, enabled: Optional[bool] = None, limit: int = 200) -> List[Dict[str, Any]]:
    ensure_schema()
    sql = "SELECT * FROM ai_agents WHERE 1=1"
    params: List[Any] = []
    if enabled is not None:
        sql += " AND enabled=?"
        params.append(int(bool(enabled)))
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(500, int(limit))))
    with main_db_pool.get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_decode_agent(row) for row in rows]


def update_agent(agent_id: int, **updates: Any) -> Dict[str, Any]:
    ensure_schema()
    allowed = {"name", "identity", "profession", "industry", "target_customer", "tone", "system_prompt", "enabled"}
    fields: List[str] = []
    values: List[Any] = []
    for key, value in updates.items():
        if key not in allowed:
            continue
        fields.append(f"{key}=?")
        values.append(int(bool(value)) if key == "enabled" else str(value or "").strip())
    if fields:
        fields.append("updated_at=?")
        values.extend([_now(), int(agent_id)])
        with main_db_pool.get_connection() as conn:
            conn.execute(f"UPDATE ai_agents SET {', '.join(fields)} WHERE id=?", values)
            conn.commit()
    return get_agent(agent_id) or {}


def bind_agent(agent_id: int, account_id: str) -> Dict[str, Any]:
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO ai_agent_bindings (agent_id, account_id, created_at) VALUES (?, ?, ?)",
            (int(agent_id), str(account_id).strip(), _now()),
        )
        conn.commit()
    return get_agent(agent_id) or {}


def unbind_agent(agent_id: int, account_id: str) -> Dict[str, Any]:
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        conn.execute("DELETE FROM ai_agent_bindings WHERE agent_id=? AND account_id=?", (int(agent_id), str(account_id).strip()))
        conn.commit()
    return get_agent(agent_id) or {}


def insert_event(event: Dict[str, Any]) -> Tuple[int, bool]:
    ensure_schema()
    now = _now()
    dedupe_key = str(event.get("dedupe_key") or "").strip()
    if not dedupe_key:
        raise ValueError("interaction event requires dedupe_key")
    with main_db_pool.get_connection() as conn:
        existing = conn.execute("SELECT id FROM interaction_events WHERE dedupe_key=?", (dedupe_key,)).fetchone()
        if existing:
            return int(existing[0]), False
        cur = conn.execute(
            """INSERT INTO interaction_events
            (task_id, platform, event_type, account_id, conversation_id, peer_key,
             source_id, user_key, content, payload_json, occurred_at, dedupe_key, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                event.get("task_id"),
                str(event.get("platform") or "douyin"),
                str(event.get("event_type") or ""),
                str(event.get("account_id") or ""),
                event.get("conversation_id"),
                event.get("peer_key"),
                event.get("source_id"),
                event.get("user_key"),
                str(event.get("content") or ""),
                _json(event.get("payload") or {}, {}),
                event.get("occurred_at") or now,
                dedupe_key,
                now,
            ),
        )
        conn.commit()
        event_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO interaction_notifications (event_id, channel, title, body, created_at) VALUES (?, 'inbox', ?, ?, ?)",
            (event_id, f"新的{str(event.get('event_type') or '互动')}事件", str(event.get("content") or ""), now),
        )
        conn.commit()
        return event_id, True


def create_action_job(*, task_id: int, event_id: int, action: Dict[str, Any], event: Dict[str, Any]) -> int:
    ensure_schema()
    now = _now()
    action_type = str(action.get("type") or action.get("action") or "").strip().lower()
    if not action_type:
        raise ValueError("interaction action requires type")
    use_agent = bool(action.get("use_agent"))
    content = str(action.get("content") or event.get("content") or "").strip()
    if use_agent and not str(action.get("content") or "").strip():
        content = ""
    # 一个事件可以配置多条私信，按动作类型和内容去重，不能只按 action_type 去重。
    import hashlib

    action_key = f"{action_type}:{hashlib.sha1(content.encode('utf-8')).hexdigest()[:16]}"
    with main_db_pool.get_connection() as conn:
        existing = conn.execute(
            "SELECT id FROM interaction_action_jobs WHERE event_id=? AND action_key=?",
            (int(event_id), action_key),
        ).fetchone()
        if existing:
            return 0
        cur = conn.execute(
            """INSERT OR IGNORE INTO interaction_action_jobs
            (task_id, event_id, action_type, action_key, use_agent, account_id, conversation_id, peer_key,
             content, status, attempts, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)""",
            (
                int(task_id),
                int(event_id),
                action_type,
                action_key,
                int(use_agent),
                str(event.get("account_id") or ""),
                event.get("conversation_id"),
                event.get("peer_key"),
                content,
                now,
                now,
            ),
        )
        conn.commit()
        return int(cur.lastrowid or 0)


def claim_pending_jobs(limit: int = 20) -> List[Dict[str, Any]]:
    ensure_schema()
    now = _now()
    with main_db_pool.get_connection() as conn:
        # A process crash must not make an already-dispatched DM eligible for
        # an automatic resend. Leave the job visible as failed for review.
        conn.execute(
            "UPDATE interaction_action_jobs SET status='failed', error=?, updated_at=? "
            "WHERE status='running' AND updated_at < datetime(?, '-15 minutes')",
            ("执行进程中断，未自动重发", now, now),
        )
        rows = conn.execute(
            "SELECT * FROM interaction_action_jobs WHERE status='pending' "
            "AND (scheduled_at IS NULL OR scheduled_at<=?) ORDER BY id LIMIT ?",
            (now, max(1, min(100, int(limit)))),
        ).fetchall()
        ids = [int(row["id"]) for row in rows]
        if ids:
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE interaction_action_jobs SET status='running', attempts=attempts+1, updated_at=? WHERE id IN ({placeholders})",
                [now, *ids],
            )
        conn.commit()
    return [dict(row) for row in rows]


def task_send_guard(task_id: int, *, daily_limit: int = 0, interval_seconds: int = 0) -> Dict[str, Any]:
    """Return the persisted task-level DM rate-limit decision."""
    ensure_schema()
    today = _now()[:10]
    with main_db_pool.get_connection() as conn:
        sent_today = int(conn.execute(
            "SELECT COUNT(*) FROM interaction_action_jobs "
            "WHERE task_id=? AND action_type IN ('send_dm','reply_dm') "
            "AND status='sent' AND substr(updated_at,1,10)=?",
            (int(task_id), today),
        ).fetchone()[0])
        latest = conn.execute(
            "SELECT updated_at FROM interaction_action_jobs "
            "WHERE task_id=? AND action_type IN ('send_dm','reply_dm') "
            "AND status='sent' ORDER BY id DESC LIMIT 1",
            (int(task_id),),
        ).fetchone()

    if daily_limit and sent_today >= int(daily_limit):
        return {"allowed": False, "reason": "daily_limit", "sent_today": sent_today}
    if interval_seconds and latest and str(latest[0] or ""):
        try:
            last_epoch = time.mktime(time.strptime(str(latest[0]), "%Y-%m-%d %H:%M:%S"))
            remaining = int(interval_seconds) - max(0, int(time.time() - last_epoch))
        except (TypeError, ValueError, OverflowError):
            remaining = 0
        if remaining > 0:
            return {"allowed": False, "reason": "interval", "retry_after": remaining, "sent_today": sent_today}
    return {"allowed": True, "sent_today": sent_today}


def defer_job(job_id: int, *, retry_after: int, error: str) -> None:
    ensure_schema()
    scheduled_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + max(1, int(retry_after))))
    with main_db_pool.get_connection() as conn:
        conn.execute(
            "UPDATE interaction_action_jobs SET status='pending', scheduled_at=?, error=?, updated_at=? WHERE id=?",
            (scheduled_at, str(error), _now(), int(job_id)),
        )
        conn.commit()


def finish_job(job_id: int, status: str, *, result: Optional[Dict[str, Any]] = None, error: str = "") -> None:
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        conn.execute(
            "UPDATE interaction_action_jobs SET status=?, result_json=?, error=?, updated_at=? WHERE id=?",
            (str(status), _json(result or {}, {}), str(error or ""), _now(), int(job_id)),
        )
        conn.commit()


def upsert_lead(
    *, platform: str, owner_account_id: str, target_user_key: str,
    peer_key: str = "", nickname: str = "", source: str = "dm",
    source_id: str = "", content: str = "", payload: Optional[Dict[str, Any]] = None,
) -> int:
    ensure_schema()
    now = _now()
    with main_db_pool.get_connection() as conn:
        row = conn.execute(
            "SELECT id FROM leads WHERE platform=? AND owner_account_id=? AND target_user_key=?",
            (platform, owner_account_id, target_user_key),
        ).fetchone()
        if row:
            lead_id = int(row[0])
            conn.execute(
                "UPDATE leads SET peer_key=COALESCE(NULLIF(?,''),peer_key), "
                "nickname=COALESCE(NULLIF(?,''),nickname), last_seen_at=?, updated_at=? WHERE id=?",
                (peer_key, nickname, now, now, lead_id),
            )
        else:
            cur = conn.execute(
                """INSERT INTO leads
                (platform, owner_account_id, target_user_key, peer_key, nickname, source, source_id,
                 status, first_seen_at, last_seen_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'new', ?, ?, ?, ?)""",
                (platform, owner_account_id, target_user_key, peer_key, nickname, source, source_id, now, now, now, now),
            )
            lead_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO lead_events (lead_id, event_type, source_id, content, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (lead_id, source, source_id, content, _json(payload or {}, {}), now),
        )
        conn.commit()
    return lead_id


def list_leads(*, owner_account_id: Optional[str] = None, status: str = "", limit: int = 200) -> List[Dict[str, Any]]:
    ensure_schema()
    sql = "SELECT * FROM leads WHERE 1=1"
    params: List[Any] = []
    if owner_account_id:
        sql += " AND owner_account_id=?"
        params.append(owner_account_id)
    if status:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY last_seen_at DESC, id DESC LIMIT ?"
    params.append(max(1, min(500, int(limit))))
    with main_db_pool.get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["tags"] = _loads(item.pop("tags_json", "[]"), [])
        items.append(item)
    return items


def update_lead(lead_id: int, *, status: Optional[str] = None, tags: Optional[Iterable[str]] = None) -> Optional[Dict[str, Any]]:
    ensure_schema()
    fields: List[str] = []
    values: List[Any] = []
    if status is not None:
        fields.append("status=?")
        values.append(str(status).strip() or "new")
    if tags is not None:
        fields.append("tags_json=?")
        values.append(_json([str(item).strip() for item in tags if str(item).strip()], []))
    if fields:
        fields.append("updated_at=?")
        values.extend([_now(), int(lead_id)])
        with main_db_pool.get_connection() as conn:
            conn.execute(f"UPDATE leads SET {', '.join(fields)} WHERE id=?", values)
            conn.commit()
    with main_db_pool.get_connection() as conn:
        row = conn.execute("SELECT * FROM leads WHERE id=?", (int(lead_id),)).fetchone()
    if not row:
        return None
    item = dict(row)
    item["tags"] = _loads(item.pop("tags_json", "[]"), [])
    return item


def list_notifications(*, unread_only: bool = False, limit: int = 100) -> List[Dict[str, Any]]:
    ensure_schema()
    sql = "SELECT * FROM interaction_notifications"
    params: List[Any] = []
    if unread_only:
        sql += " WHERE read_at IS NULL"
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(500, int(limit))))
    with main_db_pool.get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def mark_notification_read(notification_id: int) -> bool:
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        conn.execute("UPDATE interaction_notifications SET read_at=? WHERE id=?", (_now(), int(notification_id)))
        changed = conn.execute("SELECT changes()").fetchone()[0]
        conn.commit()
    return bool(changed)


def get_monitor_config() -> Dict[str, Any]:
    ensure_schema()
    with main_db_pool.get_connection() as conn:
        row = conn.execute("SELECT * FROM interaction_monitor_config WHERE id=1").fetchone()
    item = dict(row) if row else {"id": 1, "enabled": 0, "poll_seconds": 30, "account_limit": 2, "conversation_limit": 20}
    item["enabled"] = bool(item.get("enabled"))
    return item


def update_monitor_config(**updates: Any) -> Dict[str, Any]:
    ensure_schema()
    allowed = {"enabled", "poll_seconds", "account_limit", "conversation_limit"}
    fields: List[str] = []
    values: List[Any] = []
    for key, value in updates.items():
        if key not in allowed:
            continue
        fields.append(f"{key}=?")
        if key == "enabled":
            values.append(int(bool(value)))
        else:
            values.append(max(1, int(value or 1)))
    if fields:
        fields.append("updated_at=?")
        values.extend([_now(), 1])
        with main_db_pool.get_connection() as conn:
            conn.execute(f"UPDATE interaction_monitor_config SET {', '.join(fields)} WHERE id=?", values)
            conn.commit()
    return get_monitor_config()
