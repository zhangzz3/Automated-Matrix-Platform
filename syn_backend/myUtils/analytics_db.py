"""
Analytics database schema and helper functions
"""
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta
from typing import List, Dict, Optional
import json

try:
    from fastapi_app.core.timezone_utils import now_beijing_naive
except ImportError:
    # Fallback for standalone usage
    def now_beijing_naive():
        return datetime.now()

def ensure_analytics_schema(db_path: Path):
    """Create analytics tables if they don't exist"""
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        
        # Video analytics table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS video_analytics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER,
                account_id INTEGER,
                platform VARCHAR(20) NOT NULL,
                video_id VARCHAR(100),
                video_url TEXT,
                title VARCHAR(500),
                thumbnail TEXT,
                publish_date DATE,
                collected_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                play_count INTEGER DEFAULT 0,
                like_count INTEGER DEFAULT 0,
                comment_count INTEGER DEFAULT 0,
                collect_count INTEGER DEFAULT 0,
                share_count INTEGER DEFAULT 0,
                last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                match_confidence FLOAT,
                raw_data TEXT,
                FOREIGN KEY (task_id) REFERENCES tasks(id),
                FOREIGN KEY (account_id) REFERENCES accounts(id)
            )
        """)
        
        # Analytics history for trend tracking
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS analytics_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                video_analytics_id INTEGER NOT NULL,
                play_count INTEGER DEFAULT 0,
                like_count INTEGER DEFAULT 0,
                comment_count INTEGER DEFAULT 0,
                collect_count INTEGER DEFAULT 0,
                share_count INTEGER DEFAULT 0,
                recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (video_analytics_id) REFERENCES video_analytics(id)
            )
        """)

        def ensure_columns(table_name: str, columns: Dict[str, str]) -> None:
            existing = {
                row[1]
                for row in cursor.execute(f"PRAGMA table_info({table_name})").fetchall()
            }
            for column_name, column_sql in columns.items():
                if column_name not in existing:
                    cursor.execute(
                        f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}"
                    )

        ensure_columns(
            "video_analytics",
            {
                "task_id": "INTEGER",
                "account_id": "INTEGER",
                "platform": "VARCHAR(20) NOT NULL DEFAULT ''",
                "video_id": "VARCHAR(100)",
                "video_url": "TEXT",
                "title": "VARCHAR(500)",
                "thumbnail": "TEXT",
                "publish_date": "DATE",
                "collected_at": "TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP",
                "play_count": "INTEGER DEFAULT 0",
                "like_count": "INTEGER DEFAULT 0",
                "comment_count": "INTEGER DEFAULT 0",
                "collect_count": "INTEGER DEFAULT 0",
                "share_count": "INTEGER DEFAULT 0",
                "last_updated": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
                "match_confidence": "FLOAT",
                "raw_data": "TEXT",
            },
        )
        ensure_columns(
            "analytics_history",
            {
                "video_analytics_id": "INTEGER",
                "play_count": "INTEGER DEFAULT 0",
                "like_count": "INTEGER DEFAULT 0",
                "comment_count": "INTEGER DEFAULT 0",
                "collect_count": "INTEGER DEFAULT 0",
                "share_count": "INTEGER DEFAULT 0",
                "recorded_at": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
            },
        )

        # Create indexes after schema migration.
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_video_analytics_platform ON video_analytics(platform)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_video_analytics_publish_date ON video_analytics(publish_date)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_analytics_history_video_id ON analytics_history(video_analytics_id)")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS instagram_history_progress (
                account_id TEXT PRIMARY KEY, checkpoint TEXT NOT NULL
            )
        """)
        
        conn.commit()


def build_platform_video_url(platform: str, video_id: str) -> Optional[str]:
    """Build a public video URL when the collected id is a real platform id."""
    platform = (platform or "").strip().lower()
    video_id = str(video_id or "").strip()
    if not platform:
        return None

    platform_manage_urls = {
        "douyin": "https://creator.douyin.com/creator-micro/content/manage",
        "kuaishou": "https://cp.kuaishou.com/article/manage/video",
        "xiaohongshu": "https://creator.xiaohongshu.com/new/note-manager",
        "channels": "https://channels.weixin.qq.com/platform/post/list",
        "tiktok": "https://www.tiktok.com/tiktokstudio/content",
    }

    if not video_id:
        return platform_manage_urls.get(platform)

    # DOM fallback ids are local synthetic keys. Open the creator list instead of
    # producing a broken public detail URL.
    if video_id.startswith(("dy_dom_", "ks_dom_", "xhs_dom_", "channels_dom_", "tk_dom_")):
        return platform_manage_urls.get(platform)

    if platform == "bilibili":
        if video_id.upper().startswith("BV"):
            return f"https://www.bilibili.com/video/{video_id}"
        if video_id.isdigit():
            return f"https://www.bilibili.com/video/av{video_id}"
        return None
    if platform == "douyin":
        if video_id.isdigit():
            return f"https://www.douyin.com/video/{video_id}"
        return None
    if platform == "xiaohongshu":
        return f"https://www.xiaohongshu.com/explore/{video_id}"
    if platform == "kuaishou":
        return f"https://cp.kuaishou.com/statistics/work/{video_id}"
    if platform == "channels":
        # Channels does not expose a stable public web detail URL for every creator item.
        # Open the creator post list instead of returning a fake broken detail URL.
        return "https://channels.weixin.qq.com/platform/post/list"
    if platform == "tiktok":
        return platform_manage_urls.get(platform)
    return None


def _build_filter_clause(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    platform: Optional[str] = None,
    platforms: Optional[List[str]] = None,
    account_ids: Optional[List[str]] = None,
) -> tuple[str, list]:
    conditions = ["1=1"]
    params = []

    # Platform filter
    search_platforms = []
    if platforms:
        search_platforms.extend(platforms)
    if platform and platform.lower() != "all":
        search_platforms.append(platform)
    
    # Remove duplicates and empty strings
    search_platforms = list(set([p for p in search_platforms if p]))
    
    if search_platforms:
        placeholders = ','.join(['?'] * len(search_platforms))
        conditions.append(f"platform IN ({placeholders})")
        params.extend(search_platforms)

    # Account filter
    if account_ids:
        # Filter out empty strings
        valid_ids = [aid for aid in account_ids if aid]
        if valid_ids:
            placeholders = ','.join(['?'] * len(valid_ids))
            conditions.append(f"account_id IN ({placeholders})")
            params.extend(valid_ids)

    # Date filter
    if start_date:
        conditions.append("publish_date >= ?")
        params.append(start_date)
    if end_date:
        conditions.append("(CASE WHEN platform = 'instagram' THEN substr(publish_date, 1, 10) ELSE publish_date END) <= ?")
        params.append(end_date)

    return "WHERE " + " AND ".join(conditions), params


def get_analytics_summary(
    db_path: Path,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    platform: Optional[str] = None,
    platforms: Optional[List[str]] = None,
    account_ids: Optional[List[str]] = None,
) -> Dict:
    """Get analytics summary statistics"""
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        
        where_clause, params = _build_filter_clause(
            start_date, end_date, platform, platforms, account_ids
        )
        
        cursor.execute(f"""
            SELECT 
                COUNT(*) as total_videos,
                COALESCE(SUM(play_count), 0) as total_plays,
                COALESCE(SUM(like_count), 0) as total_likes,
                COALESCE(SUM(comment_count), 0) as total_comments,
                COALESCE(SUM(collect_count), 0) as total_collects,
                COALESCE(AVG(play_count), 0) as avg_play_count
            FROM video_analytics
            {where_clause}
        """, params)
        
        row = cursor.fetchone()
        
        return {
            "totalVideos": row[0],
            "totalPlays": row[1],
            "totalLikes": row[2],
            "totalComments": row[3],
            "totalCollects": row[4],
            "avgPlayCount": round(row[5], 2)
        }


def get_analytics_videos(
    db_path: Path,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: int = 100,
    platform: Optional[str] = None,
    platforms: Optional[List[str]] = None,
    account_ids: Optional[List[str]] = None,
) -> List[Dict]:
    """Get video analytics data"""
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        where_clause, params = _build_filter_clause(
            start_date, end_date, platform, platforms, account_ids
        )
        
        cursor.execute(f"""
            SELECT
                id,
                account_id as accountId,
                video_id as videoId,
                COALESCE(NULLIF(title, ''), '未命名视频') as title,
                platform,
                thumbnail,
                video_url as videoUrl,
                CASE WHEN platform = 'instagram' THEN NULLIF(publish_date, '') ELSE COALESCE(
                    NULLIF(publish_date, ''),
                    substr(NULLIF(collected_at, ''), 1, 10),
                    substr(NULLIF(last_updated, ''), 1, 10),
                    date('now')
                ) END as publishDate,
                play_count as playCount,
                like_count as likeCount,
                comment_count as commentCount,
                collect_count as collectCount,
                share_count as shareCount,
                raw_data as rawData,
                last_updated as lastUpdated
            FROM video_analytics
            {where_clause}
            ORDER BY publishDate DESC
            LIMIT ?
        """, params + [limit])
        
        videos = []
        for row in cursor.fetchall():
            item = dict(row)
            if not item.get("videoUrl"):
                item["videoUrl"] = build_platform_video_url(
                    item.get("platform") or "",
                    item.get("videoId") or "",
                )
            videos.append(item)
        return videos


CHART_GRANULARITIES = {"day", "week", "month", "year"}


def get_chart_data(
    db_path: Path,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    days: int = 7,
    platforms: Optional[List[str]] = None,
    account_ids: Optional[List[str]] = None,
    granularity: str = "day",
) -> List[Dict]:
    """Get chart data grouped by a unique calendar day, week, month, or year."""
    normalized_granularity = str(granularity or "day").strip().lower()
    if normalized_granularity not in CHART_GRANULARITIES:
        normalized_granularity = "day"

    # publish_date may contain either a date or a full timestamp. Grouping by
    # the raw value creates multiple chart points for the same visible day.
    event_date = """
        CASE WHEN platform = 'instagram' THEN NULLIF(substr(publish_date, 1, 10), '') ELSE COALESCE(
            NULLIF(substr(publish_date, 1, 10), ''),
            NULLIF(substr(collected_at, 1, 10), ''),
            NULLIF(substr(last_updated, 1, 10), ''),
            date('now')
        ) END
    """
    bucket_expressions = {
        "day": "event_date",
        # Monday is the first day of a week. The label returned is the week's
        # start date, keeping every bucket stable and unambiguous.
        "week": "date(event_date, '-' || ((CAST(strftime('%w', event_date) AS INTEGER) + 6) % 7) || ' days')",
        "month": "substr(event_date, 1, 7) || '-01'",
        "year": "substr(event_date, 1, 4) || '-01-01'",
    }
    bucket_expression = bucket_expressions[normalized_granularity]

    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()

        # Apply date filters after normalizing the timestamp to a calendar day,
        # so an end date includes every record from that day.
        where_clause, params = _build_filter_clause(
            None, None, None, platforms, account_ids
        )
        where_clause += f" AND ({event_date}) IS NOT NULL"
        if start_date:
            where_clause += f" AND ({event_date}) >= ?"
            params.append(start_date)
        if end_date:
            where_clause += f" AND ({event_date}) <= ?"
            params.append(end_date)
        
        cursor.execute(f"""
            WITH dated_metrics AS (
                SELECT
                    ({event_date}) AS event_date,
                    play_count,
                    like_count,
                    comment_count,
                    collect_count
                FROM video_analytics
                {where_clause}
            )
            SELECT
                {bucket_expression} AS date,
                SUM(play_count) AS playCount,
                SUM(like_count) AS likeCount,
                SUM(comment_count) AS commentCount,
                SUM(collect_count) AS collectCount
            FROM dated_metrics
            GROUP BY {bucket_expression}
            ORDER BY date ASC
        """, params)
        
        rows = cursor.fetchall()
        return [{
            "date": row[0], 
            "playCount": row[1],
            "likeCount": row[2],
            "commentCount": row[3],
            "collectCount": row[4]
        } for row in rows]


def insert_video_analytics(db_path: Path, data: Dict) -> int:
    """Insert new video analytics record"""
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        
        cursor.execute("""
            INSERT INTO video_analytics (
                task_id, account_id, platform, video_id, video_url,
                title, thumbnail, publish_date, collected_at, play_count, like_count,
                comment_count, collect_count, share_count, match_confidence, raw_data
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            data.get('task_id'),
            data.get('account_id'),
            data['platform'],
            data.get('video_id'),
            data.get('video_url') or build_platform_video_url(data.get('platform'), data.get('video_id')),
            data.get('title'),
            data.get('thumbnail'),
            data.get('publish_date'),
            data.get('collected_at') or now_beijing_naive().isoformat(sep=' ', timespec='seconds'),
            data.get('play_count', 0),
            data.get('like_count', 0),
            data.get('comment_count', 0),
            data.get('collect_count', 0),
            data.get('share_count', 0),
            data.get('match_confidence'),
            json.dumps(data.get('raw_data', {}))
        ))
        
        conn.commit()
        return cursor.lastrowid


def update_video_analytics(db_path: Path, video_id: int, data: Dict):
    """Update existing video analytics record"""
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        
        cursor.execute("""
            UPDATE video_analytics
            SET play_count = ?,
                like_count = ?,
                comment_count = ?,
                collect_count = ?,
                share_count = ?,
                last_updated = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (
            data.get('play_count', 0),
            data.get('like_count', 0),
            data.get('comment_count', 0),
            data.get('collect_count', 0),
            data.get('share_count', 0),
            video_id
        ))


def upsert_video_analytics_by_key(
    db_path: Path, *, platform: str, video_id: str, data: Dict, snapshot_day: Optional[str] = None,
) -> int:
    """
    Insert or update a video_analytics row by (platform, video_id).
    Returns row id.
    """
    platform = (platform or "").lower()
    video_id = str(video_id or "").strip()
    if not platform or not video_id:
        raise ValueError("platform and video_id are required for upsert")

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id
            FROM video_analytics
            WHERE platform = ?
              AND video_id = ?
            ORDER BY last_updated DESC
            LIMIT 1
            """,
            (platform, video_id),
        )
        row = cursor.fetchone()

        raw_json = json.dumps(data.get("raw_data", {}))
        video_url = data.get("video_url") or build_platform_video_url(platform, video_id)
        normalized_title = str(data.get("title") or "").strip() or "未命名视频"

        if row:
            row_id = int(row["id"])
            cursor.execute(
                """
                UPDATE video_analytics
                SET
                    task_id = COALESCE(?, task_id),
                    account_id = COALESCE(?, account_id),
                    video_url = COALESCE(?, video_url),
                    title = COALESCE(NULLIF(?, ''), title, '未命名视频'),
                    thumbnail = COALESCE(NULLIF(?, ''), thumbnail),
                    publish_date = COALESCE(NULLIF(?, ''), publish_date),
                    collected_at = ?,
                    play_count = ?,
                    like_count = ?,
                    comment_count = ?,
                    collect_count = ?,
                    share_count = ?,
                    match_confidence = COALESCE(?, match_confidence),
                    raw_data = ?,
                    last_updated = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    data.get("task_id"),
                    data.get("account_id"),
                    video_url,
                    normalized_title,
                    data.get("thumbnail"),
                    data.get("publish_date"),
                    data.get("collected_at") or now_beijing_naive().isoformat(sep=" ", timespec="seconds"),
                    data.get("play_count", 0),
                    data.get("like_count", 0),
                    data.get("comment_count", 0),
                    data.get("collect_count", 0),
                    data.get("share_count", 0),
                    data.get("match_confidence"),
                    raw_json,
                    row_id,
                ),
            )
            if snapshot_day:
                _store_daily_snapshot(conn, row_id, snapshot_day, data)
            conn.commit()
            return row_id

        cursor.execute(
            """
            INSERT INTO video_analytics (
                task_id, account_id, platform, video_id, video_url,
                title, thumbnail, publish_date, collected_at, play_count, like_count,
                comment_count, collect_count, share_count, match_confidence, raw_data
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data.get("task_id"),
                data.get("account_id"),
                platform,
                video_id,
                video_url,
                normalized_title,
                data.get("thumbnail"),
                data.get("publish_date"),
                data.get("collected_at") or now_beijing_naive().isoformat(sep=" ", timespec="seconds"),
                data.get("play_count", 0),
                data.get("like_count", 0),
                data.get("comment_count", 0),
                data.get("collect_count", 0),
                data.get("share_count", 0),
                data.get("match_confidence"),
                raw_json,
            ),
        )
        row_id = cursor.lastrowid
        if snapshot_day:
            _store_daily_snapshot(conn, row_id, snapshot_day, data)
        conn.commit()
        return row_id


def _store_daily_snapshot(conn, row_id, day, data):
    fields = ("play_count", "like_count", "comment_count", "collect_count", "share_count")
    values = [data.get(field) for field in fields]
    today = conn.execute("""
        SELECT id FROM analytics_history WHERE video_analytics_id = ?
        AND recorded_at >= ? AND recorded_at < date(?, '+1 day')
        ORDER BY id DESC LIMIT 1
    """, (row_id, day, day)).fetchone()
    if today:
        assignments = ", ".join(f"{field} = COALESCE(?, {field})" for field in fields)
        conn.execute(f"UPDATE analytics_history SET {assignments} WHERE id = ?", [*values, today[0]])
    else:
        conn.execute("""
            INSERT INTO analytics_history (
                video_analytics_id, play_count, like_count, comment_count, collect_count, share_count, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (row_id, *values, day))


def read_instagram_history_progress(db_path, account_id):
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT checkpoint FROM instagram_history_progress WHERE account_id = ?", (account_id,)).fetchone()
    return row[0] if row else "{}"


def save_instagram_history_progress(db_path, account_id, previous, progress):
    with sqlite3.connect(db_path) as conn:
        conn.execute("""
            INSERT INTO instagram_history_progress(account_id, checkpoint) VALUES (?, ?)
            ON CONFLICT(account_id) DO UPDATE SET checkpoint = excluded.checkpoint
            WHERE instagram_history_progress.checkpoint = ?
        """, (account_id, json.dumps(progress), previous))


def get_instagram_daily_deltas(db_path, *, account_ids=None, start_date=None, end_date=None):
    fields = {
        "play_count": "playCount", "like_count": "likeCount",
        "comment_count": "commentCount", "collect_count": "collectCount",
    }
    where, params = _build_filter_clause(platform="instagram", account_ids=account_ids)
    lag_fields = ", ".join(
        f"{field} - LAG({field}) OVER ordered AS {alias}" for field, alias in fields.items()
    )
    sums = ", ".join(f"SUM({alias}) AS {alias}" for alias in fields.values())
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(f"""
            WITH snapshots AS (
                SELECT h.*, substr(h.recorded_at, 1, 10) AS day,
                       ROW_NUMBER() OVER (
                           PARTITION BY h.video_analytics_id, substr(h.recorded_at, 1, 10) ORDER BY h.id DESC
                       ) AS within_day
                FROM analytics_history h
                JOIN (SELECT id FROM video_analytics {where}) v ON h.video_analytics_id = v.id
            ), deltas AS (
                SELECT day, LAG(day) OVER ordered AS previous_day, {lag_fields}
                FROM snapshots WHERE within_day = 1
                WINDOW ordered AS (PARTITION BY video_analytics_id ORDER BY day)
            )
            SELECT day AS date, {sums}
            FROM deltas
            WHERE day = date(previous_day, '+1 day') AND (? IS NULL OR day >= ?) AND (? IS NULL OR day <= ?)
            GROUP BY day
            HAVING {" OR ".join(f"SUM({alias}) IS NOT NULL" for alias in fields.values())}
            ORDER BY day
        """, [*params, start_date, start_date, end_date, end_date]).fetchall()
    return [dict(row) for row in rows]


def record_analytics_history(db_path: Path, video_analytics_id: int):
    """Record current analytics state to history for trend tracking"""
    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        
        # Get current stats
        cursor.execute("""
            SELECT play_count, like_count, comment_count, collect_count, share_count
            FROM video_analytics
            WHERE id = ?
        """, (video_analytics_id,))
        
        row = cursor.fetchone()
        if row:
            cursor.execute("""
                INSERT INTO analytics_history (
                    video_analytics_id, play_count, like_count, 
                    comment_count, collect_count, share_count
                ) VALUES (?, ?, ?, ?, ?, ?)
            """, (video_analytics_id,) + row)
            
            conn.commit()
