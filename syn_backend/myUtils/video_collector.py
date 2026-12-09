"""
Video data auto-collection system.
Collects full video lists for supported platforms using saved cookies.
"""
import sys
import asyncio

# 修复 Windows 下 Playwright 的 NotImplementedError
# Playwright 需要 ProactorEventLoop 来创建子进程
if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import os
import sqlite3
import json
import re
import socket
import ipaddress
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from utils.playwright_provider import Page, async_playwright, TimeoutError as PlaywrightTimeoutError
from loguru import logger
from contextlib import asynccontextmanager

# Always define BASE_DIR first
BASE_DIR = Path(__file__).resolve().parent.parent

try:
    from fastapi_app.core.config import settings
    DB_PATH = Path(settings.DATABASE_PATH)
    from config.conf import PLAYWRIGHT_HEADLESS
    from fastapi_app.core.timezone_utils import now_beijing_naive
except ImportError:
    DB_PATH = runtime_database_path()
    PLAYWRIGHT_HEADLESS = True  # Default to headless if config missing
    # Fallback timezone helper
    from datetime import datetime as dt
    def now_beijing_naive():
        return dt.now()

from myUtils.analytics_db import (
    build_platform_video_url,
    ensure_analytics_schema,
    upsert_video_analytics_by_key,
    read_instagram_history_progress,
    save_instagram_history_progress,
)
from myUtils.functional_route_manager import functional_route_manager
from myUtils.cookie_manager import cookie_manager
from myUtils.tikhub_client import get_tikhub_client, TikHubClient
from utils.runtime_paths import runtime_database_path, runtime_logs_dir

WAIT_TIMEOUT = int(os.getenv("COLLECT_WAIT_MS", "45000"))
HEADLESS = PLAYWRIGHT_HEADLESS
TIKHUB_MAX_PAGES = int(os.getenv("TIKHUB_MAX_PAGES", "5"))
DEFAULT_UA = os.getenv(
    "PLAYWRIGHT_UA",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36",
)
LOG_DIR = runtime_logs_dir()

LOCAL_PROXY_CANDIDATES = [
    ("127.0.0.1", 7890),
    ("127.0.0.1", 7897),
    ("127.0.0.1", 10808),
    ("127.0.0.1", 10809),
]


class VideoDataCollector:
    def __init__(self):
        self.init_database()

    def _is_synthetic_video_id(self, video_id: Any) -> bool:
        return str(video_id or "").startswith(("dy_dom_", "ks_dom_", "xhs_dom_", "channels_dom_", "tk_dom_"))

    async def _download_tiktok_oembed_cover(
        self, video: Dict[str, Any], cover_dir: Path, network: Optional[Dict[str, Any]] = None
    ) -> str:
        """Download TikTok's own oEmbed thumbnail for a public video URL."""
        video_id = str(video.get("video_id") or "").strip()
        video_url = str(video.get("video_url") or "").strip()
        if not video_id or self._is_synthetic_video_id(video_id) or not video_url:
            return ""

        try:
            async with httpx.AsyncClient(
                timeout=20,
                headers={"User-Agent": DEFAULT_UA},
                follow_redirects=True,
                proxy=self._httpx_proxy_url((network or {}).get("proxy")),
                trust_env=False,
            ) as client:
                embed_resp = await client.get("https://www.tiktok.com/oembed", params={"url": video_url})
                if embed_resp.status_code != 200:
                    return ""
                thumb_url = str((embed_resp.json() or {}).get("thumbnail_url") or "").strip()
                if not thumb_url:
                    return ""
                image_resp = await client.get(thumb_url)
                if image_resp.status_code != 200 or not image_resp.content:
                    return ""

            safe_id = re.sub(r"[^0-9A-Za-z_-]+", "_", video_id)
            cover_path = cover_dir / f"{safe_id}.jpg"
            cover_path.write_bytes(image_resp.content)
            return f"tiktok_covers/{cover_path.name}"
        except Exception as exc:
            logger.debug(f"[TikTok] Failed to download oEmbed cover for {video_id}: {exc}")
            return ""

    def _merge_recovered_ids(self, videos: List[Dict[str, Any]], recovered: List[Dict[str, Any]]) -> None:
        if not videos or not recovered:
            return
        recovered_iter = iter(recovered)
        for video in videos:
            if not self._is_synthetic_video_id(video.get("video_id")):
                continue
            recovered_video = next(recovered_iter, None)
            if not recovered_video or not recovered_video.get("video_id"):
                break
            video["video_id"] = recovered_video["video_id"]
            if not video.get("video_url") and recovered_video.get("video_url"):
                video["video_url"] = recovered_video["video_url"]
            for key in ("title", "cover_url", "publish_time", "play_count", "like_count", "comment_count", "share_count", "collect_count"):
                if not video.get(key) and recovered_video.get(key) is not None:
                    video[key] = recovered_video.get(key)

    def _first_nested_value(self, data: Any, keys: set[str]) -> Any:
        if isinstance(data, dict):
            for key, value in data.items():
                if key in keys and value not in (None, "", []):
                    return value
            for value in data.values():
                found = self._first_nested_value(value, keys)
                if found not in (None, "", []):
                    return found
        elif isinstance(data, list):
            for item in data:
                found = self._first_nested_value(item, keys)
                if found not in (None, "", []):
                    return found
        return None

    def _first_url_from_value(self, value: Any) -> str:
        if isinstance(value, str):
            return value if value.startswith(("http://", "https://")) else ""
        if isinstance(value, dict):
            for key in ("url_list", "urlList", "urls"):
                nested = value.get(key)
                if isinstance(nested, list):
                    for item in nested:
                        url = self._first_url_from_value(item)
                        if url:
                            return url
            for key in ("url", "uri", "cover_url", "thumbnail_url", "poster"):
                url = self._first_url_from_value(value.get(key))
                if url:
                    return url
            for nested in value.values():
                url = self._first_url_from_value(nested)
                if url:
                    return url
        if isinstance(value, list):
            for item in value:
                url = self._first_url_from_value(item)
                if url:
                    return url
        return ""

    def _safe_count_value(self, value: Any) -> int:
        try:
            if isinstance(value, bool):
                return 0
            if isinstance(value, (int, float)):
                return int(value)
            text = str(value or "").replace(",", "").strip().lower()
            match = re.search(r"([0-9]+(?:\.[0-9]+)?)", text)
            if not match:
                return 0
            number = float(match.group(1))
            if "k" in text:
                number *= 1000
            elif "m" in text:
                number *= 1000000
            elif "w" in text or "万" in text:
                number *= 10000
            return int(round(number))
        except Exception:
            return 0

    def _tiktok_publish_date(self, value: Any) -> str:
        if value in (None, ""):
            return ""
        try:
            if isinstance(value, str) and re.fullmatch(r"\d+", value.strip()):
                value = int(value.strip())
            if isinstance(value, (int, float)):
                timestamp = float(value)
                if timestamp > 10_000_000_000:
                    timestamp = timestamp / 1000
                return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d")
        except Exception:
            pass
        text = str(value or "").strip()
        if re.match(r"\d{4}-\d{1,2}-\d{1,2}", text):
            return text[:10]
        return text

    def _find_tiktok_item_list(self, payload: Any) -> List[Dict[str, Any]]:
        candidate_keys = {
            "items",
            "item_list",
            "itemList",
            "videos",
            "video_list",
            "videoList",
            "posts",
            "post_list",
            "contents",
            "content_list",
        }
        if isinstance(payload, dict):
            for key, value in payload.items():
                if key in candidate_keys and isinstance(value, list):
                    dict_items = [item for item in value if isinstance(item, dict)]
                    if dict_items:
                        return dict_items
            for value in payload.values():
                found = self._find_tiktok_item_list(value)
                if found:
                    return found
        elif isinstance(payload, list):
            dict_items = [item for item in payload if isinstance(item, dict)]
            if dict_items and any(
                self._first_nested_value(item, {"item_id", "itemId", "id", "video_id", "videoId"})
                for item in dict_items
            ):
                return dict_items
            for item in payload:
                found = self._find_tiktok_item_list(item)
                if found:
                    return found
        return []

    def _parse_tiktok_item_list_payload(self, payload: Any) -> List[Dict[str, Any]]:
        items = self._find_tiktok_item_list(payload)
        videos: List[Dict[str, Any]] = []
        for item in items:
            video_id = str(
                self._first_nested_value(
                    item,
                    {"item_id", "itemId", "id", "video_id", "videoId", "aweme_id", "awemeId"},
                )
                or ""
            ).strip()
            if not video_id:
                continue

            title = str(
                self._first_nested_value(item, {"title", "desc", "description", "caption", "text"})
                or ""
            ).strip()
            privacy_status = str(
                self._first_nested_value(item, {"privacy", "privacy_status", "privacyStatus", "visibility", "status"})
                or ""
            ).strip()
            raw_status = str(self._first_nested_value(item, {"status"}) or "").strip()
            raw_visibility = str(self._first_nested_value(item, {"visibility"}) or "").strip()
            if raw_visibility == "2" or raw_status in {"140"}:
                privacy_status = "private"

            video_url = str(
                self._first_nested_value(item, {"video_url", "videoUrl", "share_url", "shareUrl", "url"})
                or ""
            ).strip()
            if video_url and not video_url.startswith(("http://", "https://")):
                video_url = ""

            cover_source = self._first_nested_value(
                item,
                {"cover", "cover_url", "coverUrl", "thumbnail", "thumbnail_url", "thumbnailUrl", "poster"},
            )
            publish_source = self._first_nested_value(
                item,
                {"post_time", "postTime", "publish_time", "publishTime", "create_time", "createTime", "create_time_ms"},
            )
            videos.append(
                {
                    "video_id": video_id,
                    "video_url": video_url,
                    "title": title,
                    "cover_url": self._first_url_from_value(cover_source),
                    "publish_time": self._tiktok_publish_date(publish_source),
                    "duration": self._safe_count_value(self._first_nested_value(item, {"duration"})),
                    "play_count": self._safe_count_value(
                        self._first_nested_value(item, {"play_count", "playCount", "view_count", "viewCount", "vv"})
                    ),
                    "like_count": self._safe_count_value(
                        self._first_nested_value(item, {"like_count", "likeCount", "digg_count", "diggCount"})
                    ),
                    "comment_count": self._safe_count_value(
                        self._first_nested_value(item, {"comment_count", "commentCount"})
                    ),
                    "share_count": self._safe_count_value(
                        self._first_nested_value(item, {"share_count", "shareCount"})
                    ),
                    "collect_count": self._safe_count_value(
                        self._first_nested_value(item, {"collect_count", "collectCount", "favorite_count", "favoriteCount"})
                    ),
                    "privacy_status": privacy_status,
                    "raw_data": item,
                }
            )
        return videos

    def _merge_tiktok_videos(self, primary: List[Dict[str, Any]], fallback: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        merged: List[Dict[str, Any]] = []
        by_id: Dict[str, Dict[str, Any]] = {}
        by_key: Dict[tuple[Any, ...], Dict[str, Any]] = {}

        def add(video: Dict[str, Any]) -> None:
            video_id = str(video.get("video_id") or "").strip()
            key = (
                str(video.get("title") or "").strip(),
                str(video.get("publish_time") or "").strip(),
                int(video.get("play_count") or 0),
                int(video.get("like_count") or 0),
                int(video.get("comment_count") or 0),
            )
            existing = by_id.get(video_id) if video_id else by_key.get(key)
            if existing:
                for field, value in video.items():
                    if field == "raw_data" and existing.get(field):
                        continue
                    if existing.get(field) in (None, "", 0, []) and value not in (None, "", []):
                        existing[field] = value
                return
            copied = dict(video)
            merged.append(copied)
            if video_id:
                by_id[video_id] = copied
            by_key[key] = copied

        for item in primary or []:
            add(item)
        for item in fallback or []:
            add(item)
        return merged

    def _find_kuaishou_work_list(self, payload: Any) -> List[Dict[str, Any]]:
        candidate_keys = {
            "list",
            "items",
            "works",
            "records",
            "dataList",
            "videoList",
            "photoList",
            "resultList",
        }
        if isinstance(payload, dict):
            for key, value in payload.items():
                if key in candidate_keys and isinstance(value, list):
                    dict_items = [item for item in value if isinstance(item, dict)]
                    if dict_items:
                        return dict_items
            for value in payload.values():
                found = self._find_kuaishou_work_list(value)
                if found:
                    return found
        elif isinstance(payload, list):
            dict_items = [item for item in payload if isinstance(item, dict)]
            if dict_items and any(self._first_nested_value(item, {"photoId", "photoIdStr", "workId", "id"}) for item in dict_items):
                return dict_items
            for item in payload:
                found = self._find_kuaishou_work_list(item)
                if found:
                    return found
        return []

    def _parse_kuaishou_photo_list_payload(self, payload: Any) -> List[Dict[str, Any]]:
        items = self._find_kuaishou_work_list(payload)
        videos: List[Dict[str, Any]] = []

        for item in items:
            video_id = str(
                self._first_nested_value(item, {"photoId", "photoIdStr", "workId", "videoId", "id"}) or ""
            ).strip()
            if not video_id:
                continue

            title = str(
                self._first_nested_value(item, {"title", "caption", "desc", "description", "content"}) or ""
            ).strip()
            cover_source = self._first_nested_value(
                item,
                {"publishCoverUrl", "coverUrl", "cover", "thumbnail", "thumbnailUrl", "thumbnail_url", "poster"},
            )
            publish_source = self._first_nested_value(
                item,
                {"uploadTime", "publishTime", "publish_time", "createTime", "create_time", "timestamp"},
            )
            status = str(
                self._first_nested_value(item, {"publishStatus", "status", "visibility", "state"}) or ""
            ).strip()
            video_url = str(
                self._first_nested_value(
                    item,
                    {
                        "videoUrl",
                        "video_url",
                        "shareUrl",
                        "share_url",
                        "url",
                        "link",
                    },
                )
                or ""
            ).strip()
            if video_url and not video_url.startswith(("http://", "https://")):
                video_url = ""

            upload_time = ""
            if isinstance(publish_source, (int, float, str)) and str(publish_source).strip():
                try:
                    timestamp = float(str(publish_source).strip())
                    if timestamp > 10_000_000_000:
                        timestamp = timestamp / 1000
                    upload_time = datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    text = str(publish_source).strip()
                    upload_time = text[:19] if len(text) >= 19 else text

            videos.append(
                {
                    "video_id": video_id,
                    "video_url": video_url,
                    "title": title,
                    "cover_url": self._first_url_from_value(cover_source),
                    "publish_time": upload_time,
                    "duration": self._safe_count_value(
                        self._first_nested_value(item, {"durationSecond", "duration", "durationSeconds"})
                    ),
                    "status": status,
                    "play_count": self._safe_count_value(
                        self._first_nested_value(item, {"playCount", "viewCount", "plays", "play_count"})
                    ),
                    "comment_count": self._safe_count_value(
                        self._first_nested_value(item, {"commentCount", "commentsCount", "comment_count"})
                    ),
                    "like_count": self._safe_count_value(
                        self._first_nested_value(item, {"likeCount", "thumbUpCount", "diggCount", "like_count"})
                    ),
                    "share_count": self._safe_count_value(
                        self._first_nested_value(item, {"shareCount", "forwardCount", "share_count"})
                    ),
                    "collect_count": self._safe_count_value(
                        self._first_nested_value(item, {"collectCount", "favoriteCount", "favCount", "collect_count"})
                    ),
                    "raw_data": item,
                }
            )

        return videos

    def _merge_kuaishou_videos(self, primary: List[Dict[str, Any]], fallback: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        merged: List[Dict[str, Any]] = []
        by_id: Dict[str, Dict[str, Any]] = {}
        by_key: Dict[tuple[Any, ...], Dict[str, Any]] = {}

        def add(video: Dict[str, Any]) -> None:
            video_id = str(video.get("video_id") or "").strip()
            key = (
                str(video.get("title") or "").strip(),
                str(video.get("publish_time") or "").strip(),
                int(video.get("play_count") or 0),
                int(video.get("like_count") or 0),
                int(video.get("comment_count") or 0),
            )
            existing = by_id.get(video_id) if video_id else by_key.get(key)
            if existing:
                for field, value in video.items():
                    if field == "raw_data" and existing.get(field):
                        continue
                    if existing.get(field) in (None, "", 0, []) and value not in (None, "", []):
                        existing[field] = value
                return
            copied = dict(video)
            merged.append(copied)
            if video_id:
                by_id[video_id] = copied
            by_key[key] = copied

        for item in primary or []:
            add(item)
        for item in fallback or []:
            add(item)
        return merged

    def _find_xhs_note_list(self, payload: Any) -> List[Dict[str, Any]]:
        candidate_keys = {
            "notes",
            "note_list",
            "noteList",
            "items",
            "list",
            "data",
            "records",
            "posts",
            "result",
        }
        if isinstance(payload, dict):
            for key, value in payload.items():
                if key in candidate_keys and isinstance(value, list):
                    dict_items = [item for item in value if isinstance(item, dict)]
                    if dict_items:
                        return dict_items
            for value in payload.values():
                found = self._find_xhs_note_list(value)
                if found:
                    return found
        elif isinstance(payload, list):
            dict_items = [item for item in payload if isinstance(item, dict)]
            if dict_items and any(self._first_nested_value(item, {"note_id", "noteId", "id"}) for item in dict_items):
                return dict_items
            for item in payload:
                found = self._find_xhs_note_list(item)
                if found:
                    return found
        return []

    def _parse_xhs_note_payload(self, payload: Any) -> List[Dict[str, Any]]:
        items = self._find_xhs_note_list(payload)
        videos: List[Dict[str, Any]] = []

        for item in items:
            note_id = str(self._first_nested_value(item, {"note_id", "noteId", "id"}) or "").strip()
            if not note_id:
                continue

            title = str(
                self._first_nested_value(item, {"title", "desc", "description", "caption", "content"}) or ""
            ).strip()
            cover_source = self._first_nested_value(
                item,
                {"cover", "image_list", "images_list", "imageList", "coverUrl", "thumbnail", "poster"},
            )
            publish_source = self._first_nested_value(
                item,
                {"time", "create_time", "createTime", "publish_time", "publishTime", "post_time"},
            )
            interact = self._first_nested_value(item, {"interact_info", "interact", "stats", "stat"}) or {}
            if not isinstance(interact, dict):
                interact = {}
            image_list = self._first_nested_value(item, {"image_list", "images_list", "imageList"}) or []
            if not cover_source and isinstance(image_list, list) and image_list:
                cover_source = image_list[0]

            publish_time = ""
            if isinstance(publish_source, (int, float, str)) and str(publish_source).strip():
                try:
                    timestamp = float(str(publish_source).strip())
                    if timestamp > 10_000_000_000:
                        timestamp = timestamp / 1000
                    publish_time = datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    text = str(publish_source).strip()
                    publish_time = text[:19] if len(text) >= 19 else text

            videos.append(
                {
                    "video_id": note_id,
                    "video_url": f"https://www.xiaohongshu.com/explore/{note_id}",
                    "title": title,
                    "cover_url": self._first_url_from_value(cover_source),
                    "publish_time": publish_time,
                    "play_count": self._safe_count_value(
                        interact.get("played_count") or interact.get("expose_count") or interact.get("view_count")
                    ),
                    "like_count": self._safe_count_value(interact.get("liked_count") or interact.get("like_count")),
                    "comment_count": self._safe_count_value(interact.get("comment_count")),
                    "collect_count": self._safe_count_value(
                        interact.get("collected_count") or interact.get("collect_count")
                    ),
                    "share_count": self._safe_count_value(interact.get("shared_count") or interact.get("share_count")),
                    "raw_data": item,
                }
            )

        return videos

    def _merge_xhs_videos(self, primary: List[Dict[str, Any]], fallback: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        merged: List[Dict[str, Any]] = []
        by_id: Dict[str, Dict[str, Any]] = {}
        by_key: Dict[tuple[Any, ...], Dict[str, Any]] = {}

        def add(video: Dict[str, Any]) -> None:
            video_id = str(video.get("video_id") or "").strip()
            key = (
                str(video.get("title") or "").strip(),
                str(video.get("publish_time") or "").strip(),
                int(video.get("like_count") or 0),
                int(video.get("comment_count") or 0),
            )
            existing = by_id.get(video_id) if video_id else by_key.get(key)
            if existing:
                for field, value in video.items():
                    if field == "raw_data" and existing.get(field):
                        continue
                    if existing.get(field) in (None, "", 0, []) and value not in (None, "", []):
                        existing[field] = value
                return
            copied = dict(video)
            merged.append(copied)
            if video_id:
                by_id[video_id] = copied
            by_key[key] = copied

        for item in primary or []:
            add(item)
        for item in fallback or []:
            add(item)
        return merged

    async def _save_tiktok_collected_videos(self, account_id: str, videos: List[Dict[str, Any]]) -> Dict[str, Any]:
        saved_count = 0
        saved_videos: List[Dict[str, Any]] = []
        for video in videos or []:
            if not video.get("video_id"):
                continue
            privacy_status = str(video.get("privacy_status") or "").strip().lower()
            if privacy_status in {"only me", "only you", "private", "仅自己", "私密"}:
                logger.info(
                    "[TikTok] Skip private/hidden post: "
                    f"{video.get('video_id')} title={video.get('title')!r}"
                )
                continue
            video_id = str(video.get("video_id") or "")
            if video_id.startswith("tk_dom_") and not video.get("video_url"):
                title = str(video.get("title") or "").strip()
                if not video.get("publish_time") or title.lower() in {"dear users,", "dear users"}:
                    logger.warning(
                        "[TikTok] Skip synthetic DOM fallback without valid post data: "
                        f"{video_id} title={title!r}"
                    )
                    continue
            self.save_video_data(account_id, "tiktok", video)
            saved_count += 1
            saved_videos.append(video)

        if saved_count == 0:
            return {"success": False, "error": "No TikTok videos found", "count": 0, "videos": []}
        deleted_count = self._cleanup_missing_videos_after_success(account_id, "tiktok", saved_videos)
        return {"success": True, "count": saved_count, "videos": videos, "deleted_stale": deleted_count}

    def _cleanup_missing_videos_after_success(
        self,
        account_id: str,
        platform: str,
        current_videos: List[Dict[str, Any]],
    ) -> int:
        """
        Remove old analytics rows that no longer exist in the latest successful
        full collection result for the same account/platform.

        This is intentionally called only after a collector has saved at least
        one current item. Network/login/layout failures must not delete old data.
        """
        platform = (platform or "").strip().lower()
        account_id = str(account_id or "").strip()
        current_ids = sorted({
            str(video.get("video_id") or "").strip()
            for video in current_videos or []
            if str(video.get("video_id") or "").strip()
        })
        if not platform or not account_id or not current_ids:
            return 0

        placeholders = ",".join("?" for _ in current_ids)
        try:
            with sqlite3.connect(DB_PATH) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                rows = cursor.execute(
                    f"""
                    SELECT id, video_id, title
                    FROM video_analytics
                    WHERE platform = ?
                      AND CAST(account_id AS TEXT) = ?
                      AND video_id NOT IN ({placeholders})
                    """,
                    [platform, account_id, *current_ids],
                ).fetchall()
                if not rows:
                    return 0

                stale_row_ids = [int(row["id"]) for row in rows]
                stale_placeholders = ",".join("?" for _ in stale_row_ids)
                history_exists = cursor.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='analytics_history'"
                ).fetchone()
                if history_exists:
                    cursor.execute(
                        f"DELETE FROM analytics_history WHERE video_analytics_id IN ({stale_placeholders})",
                        stale_row_ids,
                    )
                cursor.execute(
                    f"DELETE FROM video_analytics WHERE id IN ({stale_placeholders})",
                    stale_row_ids,
                )
                deleted_count = cursor.rowcount
                conn.commit()
                logger.info(
                    f"[Collector] Cleaned {deleted_count} stale {platform} videos "
                    f"for account={account_id}: {[row['video_id'] for row in rows[:20]]}"
                )
                return int(deleted_count or 0)
        except Exception as exc:
            logger.warning(f"[Collector] Stale video cleanup failed for {platform}/{account_id}: {exc}")
            return 0

    def _cleanup_orphan_account_video_data(self, platform_filter: Optional[str] = None) -> int:
        """Remove analytics rows whose account_id no longer exists in the system account list."""
        try:
            active_account_ids = {
                str(account.get("account_id") or "").strip()
                for account in cookie_manager.list_flat_accounts()
                if str(account.get("account_id") or "").strip()
            }
            if not active_account_ids:
                return 0

            account_placeholders = ",".join("?" for _ in active_account_ids)
            params: List[Any] = list(active_account_ids)
            platform_clause = ""
            if platform_filter:
                platform_clause = " AND platform = ?"
                params.append(platform_filter.strip().lower())

            with sqlite3.connect(DB_PATH) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                rows = cursor.execute(
                    f"""
                    SELECT id, account_id, platform, video_id
                    FROM video_analytics
                    WHERE COALESCE(CAST(account_id AS TEXT), '') <> ''
                      AND CAST(account_id AS TEXT) NOT IN ({account_placeholders})
                      {platform_clause}
                    """,
                    params,
                ).fetchall()
                if not rows:
                    return 0

                row_ids = [int(row["id"]) for row in rows]
                row_placeholders = ",".join("?" for _ in row_ids)
                history_exists = cursor.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='analytics_history'"
                ).fetchone()
                if history_exists:
                    cursor.execute(
                        f"DELETE FROM analytics_history WHERE video_analytics_id IN ({row_placeholders})",
                        row_ids,
                    )
                cursor.execute(
                    f"DELETE FROM video_analytics WHERE id IN ({row_placeholders})",
                    row_ids,
                )
                deleted_count = cursor.rowcount
                conn.commit()
                logger.info(
                    f"[Collector] Cleaned {deleted_count} orphan-account videos "
                    f"platform={platform_filter or 'all'}"
                )
                return int(deleted_count or 0)
        except Exception as exc:
            logger.warning(f"[Collector] Orphan account video cleanup failed: {exc}")
            return 0

    async def _try_recover_video_ids(
        self,
        label: str,
        coro,
        timeout_seconds: int = 25,
    ) -> List[Dict[str, Any]]:
        """Run optional detail-id recovery without letting analytics refresh hang."""
        try:
            return await asyncio.wait_for(coro, timeout=timeout_seconds)
        except asyncio.TimeoutError:
            logger.warning(f"[{label}] Detail id recovery timed out after {timeout_seconds}s")
        except Exception as exc:
            logger.warning(f"[{label}] Detail id recovery failed: {exc}")
        return []

    def _build_launch_args(self) -> Dict[str, Any]:
        """Build Playwright launch args with optional local Chrome path."""
        args: Dict[str, Any] = {
            "headless": HEADLESS,
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        try:
            from config.conf import LOCAL_CHROME_PATH
            if LOCAL_CHROME_PATH:
                args["executable_path"] = str(LOCAL_CHROME_PATH)
        except Exception:
            pass
        return args

    @staticmethod
    def _proxy_free_env(environment: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        source = environment if isinstance(environment, dict) else os.environ
        proxy_names = {"http_proxy", "https_proxy", "all_proxy"}
        return {
            str(name): str(value)
            for name, value in source.items()
            if str(name).lower() not in proxy_names
        }

    def _build_network_launch_args(self, network: Dict[str, Any]) -> Dict[str, Any]:
        """Build browser args from the account policy and remove environment proxy leakage."""
        launch_args = self._build_launch_args()
        launch_args["env"] = self._proxy_free_env(launch_args.get("env"))
        proxy = network.get("proxy")
        if proxy:
            launch_args["proxy"] = proxy
        else:
            launch_args.setdefault("args", [])
            launch_args["args"].extend(["--no-proxy-server", "--proxy-bypass-list=*"])
        return launch_args

    @staticmethod
    def _httpx_proxy_url(proxy: Any) -> Optional[str]:
        if not isinstance(proxy, dict):
            return None
        server = str(proxy.get("server") or "").strip()
        if not server:
            return None
        username = str(proxy.get("username") or "").strip()
        password = str(proxy.get("password") or "").strip()
        if username and password and "://" in server:
            scheme, rest = server.split("://", 1)
            from urllib.parse import quote
            server = f"{scheme}://{quote(username)}:{quote(password)}@{rest}"
        return server

    def _resolve_collection_network(self, account_id: str, platform: str) -> Dict[str, Any]:
        from myUtils.account_network import resolve_account_network

        network = resolve_account_network(account_id, platform=platform)
        logger.info(
            f"[{platform} Collector] account={account_id} network={network.get('mode')} "
            f"proxy={(network.get('proxy') or {}).get('server') or '-'}"
        )
        return network

    def _normalize_proxy(self, proxy: Any) -> Optional[Dict[str, str]]:
        if not proxy:
            return None
        if isinstance(proxy, dict):
            return proxy if proxy.get("server") else None
        proxy_text = str(proxy).strip()
        if not proxy_text:
            return None
        if "://" not in proxy_text:
            proxy_text = f"http://{proxy_text}"
        return {"server": proxy_text}

    def _detect_local_proxy(self, platform: str = "") -> Optional[Dict[str, str]]:
        """Creator pages can close direct connections; reuse local proxy when present."""
        platform_prefix = platform.upper() if platform else ""
        env_names = []
        if platform_prefix:
            env_names.append(f"{platform_prefix}_PROXY_SERVER")
        env_names.extend(["XHS_PROXY_SERVER", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"])
        for env_name in env_names:
            proxy = self._normalize_proxy(os.getenv(env_name))
            if proxy:
                return proxy

        for host, port in LOCAL_PROXY_CANDIDATES:
            try:
                with socket.create_connection((host, port), timeout=0.3):
                    return {"server": f"http://{host}:{port}"}
            except OSError:
                continue
        return None

    def _detect_xhs_proxy(self) -> Optional[Dict[str, str]]:
        """Backward-compatible wrapper for existing XHS code."""
        return self._detect_local_proxy("xhs")

    @staticmethod
    def _enum_value(value: Any) -> str:
        return str(getattr(value, "value", value) or "").strip().lower()

    def _resolve_tiktok_collection_network(self, account_id: str) -> Dict[str, Any]:
        """Resolve TikTok collection networking from the account IP binding."""
        return self._resolve_collection_network(account_id, "tiktok")

    @staticmethod
    def _extract_public_ip(text: str) -> str:
        candidates: List[str] = []
        raw_text = str(text or "")
        for line in raw_text.splitlines():
            if line.strip().lower().startswith("ip="):
                candidates.append(line.split("=", 1)[1].strip())
        try:
            payload = json.loads(raw_text)
            if isinstance(payload, dict):
                candidates.extend([str(payload.get("ip") or ""), str(payload.get("origin") or "")])
            elif isinstance(payload, str):
                candidates.append(payload)
        except Exception:
            candidates.append(raw_text)

        for raw_candidate in candidates:
            for candidate in raw_candidate.replace(",", " ").split():
                normalized = candidate.strip().strip("[]")
                if normalized.lower().startswith("ip="):
                    normalized = normalized.split("=", 1)[1].strip()
                try:
                    return str(ipaddress.ip_address(normalized))
                except ValueError:
                    continue
        return ""

    async def _verify_tiktok_collection_outbound_ip(
        self,
        context: Any,
        network: Dict[str, Any],
        account_id: str,
    ) -> str:
        errors: List[str] = []
        for check_url in (
            "https://www.cloudflare.com/cdn-cgi/trace",
            "https://api.ipify.org?format=json",
            "https://httpbin.org/ip",
        ):
            check_page = await context.new_page()
            try:
                response = await check_page.goto(check_url, wait_until="domcontentloaded", timeout=20000)
                status = int(getattr(response, "status", 0) or 0)
                if status and not 200 <= status < 400:
                    raise RuntimeError(f"HTTP {status}")
                body_text = await check_page.locator("body").inner_text(timeout=5000)
                outbound_ip = self._extract_public_ip(body_text)
                if not outbound_ip:
                    raise RuntimeError("响应中未找到公网IP")
                logger.info(
                    f"[TikTok Collector] outbound verified account={account_id} "
                    f"mode={network.get('mode')} ip_id={network.get('ip_id') or '-'} "
                    f"outbound={outbound_ip}"
                )
                return outbound_ip
            except Exception as exc:
                errors.append(f"{check_url}: {exc}")
            finally:
                try:
                    await check_page.close()
                except Exception:
                    pass

        detail = "；".join(errors[-2:])
        if network.get("mode") == "bound_proxy":
            raise RuntimeError(
                f"TikTok账号绑定代理的采集出口验证失败，已停止且不会改用本机直连：{detail}"
            )
        logger.warning(
            f"[TikTok Collector] outbound check unavailable account={account_id} "
            f"mode={network.get('mode')}: {detail}"
        )
        return ""

    def _resolve_cookie_path(self, cookie_file: str) -> Path:
        """Resolve cookie path from filename, relative path, or absolute path."""
        if not cookie_file:
            return cookie_manager._resolve_cookie_path("")
        return cookie_manager._resolve_cookie_path(cookie_file)

    def init_database(self):
        """Ensure the analytics table exists and has current schema."""
        db_str = str(DB_PATH)
        try:
            DB_PATH.parent.mkdir(parents=True, exist_ok=True)
            ensure_analytics_schema(DB_PATH)
            with sqlite3.connect(db_str) as conn:
                cursor = conn.cursor()
                
                # 1. Create table
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS video_analytics (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        account_id TEXT NOT NULL,
                        platform TEXT NOT NULL,
                        video_id TEXT NOT NULL,
                        title TEXT,
                        cover_url TEXT,
                        publish_time TEXT,
                        duration INTEGER,
                        play_count INTEGER DEFAULT 0,
                        like_count INTEGER DEFAULT 0,
                        comment_count INTEGER DEFAULT 0,
                        share_count INTEGER DEFAULT 0,
                        collect_count INTEGER DEFAULT 0,
                        status TEXT DEFAULT 'published',
                        collected_at TEXT NOT NULL,
                        UNIQUE(account_id, video_id)
                    )
                    """
                )

                # 2. Add missing columns (migration)
                cursor.execute("PRAGMA table_info(video_analytics)")
                existing_cols = {row[1] for row in cursor.fetchall()}

                def add_col(name, ddl):
                    if name not in existing_cols:
                        cursor.execute(f"ALTER TABLE video_analytics ADD COLUMN {name} {ddl}")

                add_col("cover_url", "TEXT")
                add_col("publish_time", "TEXT")
                add_col("duration", "INTEGER")
                add_col("play_count", "INTEGER DEFAULT 0")
                add_col("like_count", "INTEGER DEFAULT 0")
                add_col("comment_count", "INTEGER DEFAULT 0")
                add_col("share_count", "INTEGER DEFAULT 0")
                add_col("collect_count", "INTEGER DEFAULT 0")
                add_col("completion_rate", "REAL")
                add_col("avg_watch_time", "INTEGER")
                add_col("status", "TEXT DEFAULT 'published'")
                add_col("collected_at", "TEXT")
                add_col("video_url", "TEXT")
                add_col("thumbnail", "TEXT")
                add_col("publish_date", "DATE")
                add_col("last_updated", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
                add_col("match_confidence", "FLOAT")
                add_col("raw_data", "TEXT")

                # 3. Create indexes
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_v_a_account ON video_analytics(account_id)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_v_a_platform ON video_analytics(platform)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_v_a_collected ON video_analytics(collected_at)")
                
                conn.commit()
                print("[Collector] Database initialized (consolidated)")
        except Exception as e:
            logger.error(f"[Collector] Database init failed at {db_str}: {e}")

    async def _recover_id_by_clicking(self, page: Page, item_selector: str, index: int, platform: str) -> Optional[str]:
        """通过点击元素并在详情页提取 ID"""
        try:
            items = await page.query_selector_all(item_selector)
            if index < len(items):
                item = items[index]
                async with page.expect_popup() as popup_info:
                    await item.click()
                detail_page = await popup_info.value
                await detail_page.wait_for_load_state("networkidle")
                url = detail_page.url
                video_id = None
                if platform == "kuaishou":
                    m = re.search(r"photoId=([\w-]+)", url) or re.search(r"short-video/([\w-]+)", url)
                    if m: video_id = m.group(1)
                elif platform == "douyin":
                    m = re.search(r"work-detail/(\d+)", url) or re.search(r"video/(\d+)", url)
                    if m: video_id = m.group(1)
                
                await detail_page.close()
                return video_id
        except Exception as e:
            logger.warning(f"Failed to recover ID by clicking: {e}")
        return None

    def _proximity_match_and_recover(self, account_id: str, platform: str, scraped_video: Dict[str, Any]):
        """
        近似对比与 ID 回收逻辑。
        对比维度：标题、预览图、发布时间、标签。
        """
        try:
            with sqlite3.connect(DB_PATH) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                
                title = scraped_video.get("title", "").strip()
                publish_time_str = scraped_video.get("publish_time", "")
                video_id = scraped_video.get("video_id")
                scraped_tags = scraped_video.get("tags", [])
                
                if not video_id:
                    return

                cursor.execute("PRAGMA table_info(publish_tasks)")
                task_columns = {row["name"] for row in cursor.fetchall()}
                if not task_columns or "video_id" not in task_columns:
                    logger.debug("[Collector] publish_tasks.video_id missing; skip task id recovery")
                    return

                # 查找匹配的任务 (24小时内或待处理的)
                query = """
                SELECT * FROM publish_tasks 
                WHERE platform = ? AND account_id = ? AND (video_id IS NULL OR video_id = '')
                AND status IN ('pending', 'success', 'publishing')
                ORDER BY created_at DESC LIMIT 50
                """
                cursor.execute(query, (platform, account_id))
                tasks = cursor.fetchall()

                best_match = None
                for task in tasks:
                    task_title = (task["title"] or "").strip()
                    task_tags = json.loads(task["tags"]) if "tags" in task_columns and task["tags"] else []
                    
                    # 1. 标题完全匹配或高度相似
                    if title and task_title:
                        if title == task_title or title in task_title or task_title in title:
                            best_match = task
                            break
                    
                    # 2. 标签匹配 (如果有)
                    if scraped_tags and task_tags:
                        overlap = set(scraped_tags) & set(task_tags)
                        if len(overlap) >= 1: # 至少有一个标签相同
                            # 这里可以进一步结合标题或时间
                            if not title or not task_title or (title[:5] == task_title[:5]):
                                best_match = task
                                break

                if best_match:
                    task_id = best_match["task_id"]
                    update_fields = ["video_id = ?", "status = 'success'"]
                    update_values = [video_id]
                    if "published_at" in task_columns:
                        update_fields.append("published_at = ?")
                        update_values.append(publish_time_str)
                    update_values.append(task_id)
                    cursor.execute(
                        f"UPDATE publish_tasks SET {', '.join(update_fields)} WHERE task_id = ?",
                        update_values,
                    )
                    logger.info(f"Recovered video_id {video_id} for platform {platform} matching task {task_id}")
                    conn.commit()
                    
                    # 同时尝试同步到 manual_tasks (如果 task_id 对应)
                    # ...
        except Exception as e:
            logger.error(f"Error in proximity matching: {e}")

    def save_video_data(self, account_id: str, platform: str, video: Dict[str, Any]):
        """Save video data using analytics_db helper and trigger recovery."""
        # ✅ CRITICAL: Validate video_id before saving
        video_id = video.get("video_id")
        if not video_id or not str(video_id).strip():
            logger.warning(f"[Collector] Skipping video without valid ID: {video.get('title', 'NO_TITLE')[:40]}")
            return

        data_to_save = {
            "account_id": account_id,
            "platform": platform,
            "video_id": str(video_id).strip(),
            "video_url": (
                ""
                if platform == "tiktok" and self._is_synthetic_video_id(str(video_id).strip())
                else video.get("video_url") or build_platform_video_url(platform, str(video_id).strip())
            ),
            "title": (video.get("title") or "").strip() or "未命名视频",
            "thumbnail": video.get("cover_url") or "",
            "publish_date": (video.get("publish_time") or "").strip() or now_beijing_naive().date().isoformat(),
            "play_count": video.get("play_count") or 0,
            "like_count": video.get("like_count") or 0,
            "comment_count": video.get("comment_count") or 0,
            "share_count": video.get("share_count") or 0,
            "collect_count": video.get("collect_count") or 0,
            "collected_at": now_beijing_naive().isoformat(),
            "raw_data": video
        }

        if platform == "tiktok" and self._is_synthetic_video_id(data_to_save["video_id"]):
            try:
                with sqlite3.connect(DB_PATH) as conn:
                    row = conn.execute(
                        """
                        SELECT video_id
                        FROM video_analytics
                        WHERE platform = ?
                          AND account_id = ?
                          AND title = ?
                          AND publish_date = ?
                        ORDER BY
                          CASE WHEN video_id LIKE 'tk_dom_%' THEN 1 ELSE 0 END,
                          last_updated DESC
                        LIMIT 1
                        """,
                        (
                            platform,
                            account_id,
                            data_to_save["title"],
                            data_to_save["publish_date"],
                        ),
                    ).fetchone()
                if row and row[0]:
                    data_to_save["video_id"] = str(row[0])
            except Exception as exc:
                logger.debug(f"[TikTok] Failed to reuse existing synthetic key: {exc}")

        try:
            upsert_video_analytics_by_key(
                DB_PATH,
                platform=platform,
                video_id=data_to_save["video_id"],
                data=data_to_save
            )
            logger.debug(f"[Collector] Saved {platform} video {data_to_save['video_id']}: {data_to_save['title'][:30] if data_to_save['title'] else 'NO_TITLE'}")
        except Exception as e:
            logger.error(f"[Collector] Error saving to DB: {e}")
            return

        # 触发 ID 回写到后端任务表
        self._proximity_match_and_recover(account_id, platform, video)

    async def collect_douyin_data_api(self, cookie_file: str, account_id: str) -> Dict[str, Any]:
        cookies = self._load_cookie_list(cookie_file)
        if not cookies:
            return {"success": False, "error": "Cookie file not found or invalid"}

        cookie_header = self._cookie_header(cookies, domain_filter="douyin.com") or self._cookie_header(cookies)
        if not cookie_header:
            return {"success": False, "error": "No cookie header available"}

        headers = {
            "User-Agent": DEFAULT_UA,
            "Referer": "https://creator.douyin.com/",
            "Cookie": cookie_header,
        }

        url = "https://creator.douyin.com/web/api/media/aweme/list"
        cursor = 0
        has_more = True
        videos: List[Dict[str, Any]] = []
        rounds = 0

        try:
            network = self._resolve_collection_network(account_id, "douyin")
        except Exception as exc:
            logger.error(f"[Douyin Collector] account={account_id} network resolution failed: {exc}")
            return {"success": False, "error": str(exc), "network_mode": "network_error"}

        async with httpx.AsyncClient(
            headers=headers,
            timeout=30.0,
            proxy=self._httpx_proxy_url(network.get("proxy")),
            trust_env=False,
        ) as client:
            while has_more and rounds < 200:
                rounds += 1
                try:
                    resp = await client.get(url, params={"cursor": cursor, "count": 20, "status": 1})
                except httpx.HTTPError as exc:  # noqa: BLE001
                    return {"success": False, "error": f"Request failed: {exc}"}

                if resp.status_code >= 400:
                    detail = ""
                    try:
                        detail = resp.text
                    except Exception:
                        pass
                    return {"success": False, "error": f"HTTP {resp.status_code}: {detail}"}

                data = resp.json()
                payload = data.get("data") or data
                aweme_list = payload.get("aweme_list") or []
                for item in aweme_list:
                    stats = item.get("statistics", {}) if isinstance(item, dict) else {}
                    title = item.get("desc") or item.get("title") or ""
                    cover = None
                    try:
                        cover = item.get("video", {}).get("cover", {}).get("url_list", [None])[0]
                    except Exception:
                        cover = None
                    videos.append(
                        {
                            "video_id": item.get("aweme_id") or "",
                            "title": title,
                            "cover_url": cover,
                            "play_count": stats.get("play_count") or stats.get("play_count_v2") or 0,  # ✅ Standardized
                            "like_count": stats.get("digg_count") or 0,  # ✅ Standardized
                            "comment_count": stats.get("comment_count") or 0,  # ✅ Standardized
                            "share_count": stats.get("share_count") or 0,  # ✅ Standardized
                            "publish_time": item.get("create_time"),
                        }
                    )

                has_more_raw = payload.get("has_more")
                has_more = has_more_raw in (1, "1", True)
                cursor = payload.get("cursor", cursor + 20)

        saved_count = 0
        saved_videos: List[Dict[str, Any]] = []
        for video in videos:
            if video.get("video_id"):
                self.save_video_data(account_id, "douyin", video)
                saved_count += 1
                saved_videos.append(video)
        deleted_count = self._cleanup_missing_videos_after_success(account_id, "douyin", saved_videos) if saved_count > 0 else 0

        return {"success": True, "count": saved_count, "videos": videos, "deleted_stale": deleted_count}

    def _load_cookie_list(self, cookie_file: str) -> List[Dict[str, Any]]:
        """Load cookies from playwright storage or raw list."""
        path = self._resolve_cookie_path(cookie_file)
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return []

        cookies: List[Dict[str, Any]] = []
        if isinstance(data, dict):
            if isinstance(data.get("cookies"), list):
                cookies = data.get("cookies", [])
            elif isinstance(data.get("origins"), list):
                for origin in data.get("origins", []):
                    cookies.extend(origin.get("cookies", []))
        elif isinstance(data, list):
            cookies = data
        return cookies

    def _cookie_header(self, cookies: List[Dict[str, Any]], domain_filter: Optional[str] = None) -> str:
        """Build Cookie header string from cookie list."""
        pairs = []
        for c in cookies:
            if not c or "name" not in c or "value" not in c:
                continue
            if domain_filter and domain_filter not in (c.get("domain") or ""):
                continue
            pairs.append(f"{c['name']}={c['value']}")
        return "; ".join(pairs)

    async def collect_kuaishou_data_tikhub(
        self,
        account: Dict[str, Any],
        client: TikHubClient,
        max_pages: int,
    ) -> Dict[str, Any]:
        user_id = (account.get("user_id") or "").strip()
        if not user_id:
            return {"success": False, "error": "TikHub requires Kuaishou user_id (eid) in account.user_id"}
        if user_id.isdigit():
            return {"success": False, "error": "TikHub requires Kuaishou eid (non-numeric). Update account.user_id"}

        videos, pages = await client.collect_kuaishou_posts(user_id=user_id, max_pages=max_pages)
        saved_count = 0
        saved_videos: List[Dict[str, Any]] = []
        for video in videos:
            if video.get("video_id"):
                self.save_video_data(account["account_id"], "kuaishou", video)
                saved_count += 1
                saved_videos.append(video)
        deleted_count = self._cleanup_missing_videos_after_success(account["account_id"], "kuaishou", saved_videos) if saved_count > 0 else 0

        return {
            "success": saved_count > 0,
            "count": saved_count,
            "videos": videos,
            "pages": pages,
            "source": "tikhub",
            "deleted_stale": deleted_count,
        }

    async def collect_xiaohongshu_data_tikhub(
        self,
        account: Dict[str, Any],
        client: TikHubClient,
        max_pages: int,
    ) -> Dict[str, Any]:
        user_id = (account.get("user_id") or "").strip()
        if not user_id:
            return {"success": False, "error": "TikHub requires Xiaohongshu user_id in account.user_id"}

        videos, pages = await client.collect_xiaohongshu_notes(user_id=user_id, max_pages=max_pages)
        saved_count = 0
        saved_videos: List[Dict[str, Any]] = []
        for video in videos:
            if video.get("video_id"):
                self.save_video_data(account["account_id"], "xiaohongshu", video)
                saved_count += 1
                saved_videos.append(video)
        deleted_count = self._cleanup_missing_videos_after_success(account["account_id"], "xiaohongshu", saved_videos) if saved_count > 0 else 0

        return {
            "success": saved_count > 0,
            "count": saved_count,
            "videos": videos,
            "pages": pages,
            "source": "tikhub",
            "deleted_stale": deleted_count,
        }

    async def collect_channels_data_tikhub(
        self,
        account: Dict[str, Any],
        client: TikHubClient,
        max_pages: int,
    ) -> Dict[str, Any]:
        username = (account.get("user_id") or account.get("name") or "").strip()
        if not username:
            return {"success": False, "error": "TikHub requires WeChat Channels username in account.user_id"}

        videos, pages = await client.collect_channels_home(username=username, max_pages=max_pages)
        saved_count = 0
        saved_videos: List[Dict[str, Any]] = []
        for video in videos:
            if video.get("video_id"):
                self.save_video_data(account["account_id"], "channels", video)
                saved_count += 1
                saved_videos.append(video)
        deleted_count = self._cleanup_missing_videos_after_success(account["account_id"], "channels", saved_videos) if saved_count > 0 else 0

        return {
            "success": saved_count > 0,
            "count": saved_count,
            "videos": videos,
            "pages": pages,
            "source": "tikhub",
            "deleted_stale": deleted_count,
        }

    async def _collect_with_scroll(
        self,
        page: Page,
        extract_script: str,
        *,
        scroll_script: Optional[str] = None,
        max_rounds: int = 30,
        wait_ms: int = 800,
    ) -> List[Dict[str, Any]]:
        """
        Repeatedly extract items while scrolling to load more results.
        Stops after two rounds with no new items or hitting max_rounds.
        """
        collected: Dict[str, Dict[str, Any]] = {}
        idle_rounds = 0

        for _ in range(max_rounds):
            try:
                items = await page.evaluate(extract_script)
            except Exception as exc:  # noqa: BLE001
                print(f"[Collector] Extract failed: {exc}")
                break

            if not items:
                items = []

            new_items = 0
            for item in items:
                video_id = item.get("video_id") or item.get("id")
                if video_id and video_id not in collected:
                    collected[video_id] = item
                    new_items += 1

            if new_items == 0:
                idle_rounds += 1
            else:
                idle_rounds = 0

            scroll_js = scroll_script or "window.scrollTo(0, document.body.scrollHeight);"
            try:
                await page.evaluate(scroll_js)
            except Exception:
                pass
            await page.wait_for_timeout(wait_ms)

            if idle_rounds >= 2:
                break

        return list(collected.values())

    async def collect_kuaishou_data(self, cookie_file: str, account_id: str) -> Dict[str, Any]:
        """Collect Kuaishou videos for the given account."""
        print("[Kuaishou] Start collecting data...")

        cookie_path = self._resolve_cookie_path(cookie_file)
        if not cookie_path.exists():
            return {"success": False, "error": "Cookie file not found"}

        try:
            network = self._resolve_collection_network(account_id, "kuaishou")
        except Exception as exc:
            logger.error(f"[Kuaishou Collector] account={account_id} network resolution failed: {exc}")
            return {"success": False, "error": str(exc), "network_mode": "network_error"}

        async with async_playwright() as p:
            launch_args = self._build_network_launch_args(network)

            browser = await p.chromium.launch(**launch_args)
            context = await browser.new_context(
                storage_state=cookie_path,
                user_agent=DEFAULT_UA,
                viewport={"width": 1366, "height": 768},
            )
            page = await context.new_page()
            api_videos: List[Dict[str, Any]] = []
            api_seen_ids: set[str] = set()

            async def capture_photo_list(response):
                if "/rest/cp/works/v2/video/pc/photo/list" not in response.url:
                    return
                if response.request.method.upper() != "POST":
                    return
                try:
                    payload = await response.json()
                except Exception:
                    try:
                        payload = json.loads(await response.text())
                    except Exception:
                        return
                parsed = self._parse_kuaishou_photo_list_payload(payload)
                if not parsed:
                    return
                for video in parsed:
                    video_id = str(video.get("video_id") or "").strip()
                    if video_id:
                        if video_id in api_seen_ids:
                            continue
                        api_seen_ids.add(video_id)
                    api_videos.append(video)
                logger.info(f"[Kuaishou] Captured {len(parsed)} videos from photo/list API")

            page.on("response", lambda response: asyncio.create_task(capture_photo_list(response)))

            try:
                await page.goto(
                    "https://cp.kuaishou.com/article/manage/video",
                    wait_until="domcontentloaded",
                    timeout=WAIT_TIMEOUT,
                )
                try:
                    await page.wait_for_load_state("networkidle", timeout=15000)
                except PlaywrightTimeoutError:
                    pass

                body_text = ""
                try:
                    body_text = await page.locator("body").inner_text(timeout=5000)
                except Exception:
                    body_text = ""
                if "login" in page.url or ("立即登录" in body_text and "作品管理" not in body_text):
                    return {"success": False, "error": "Login expired"}

                # 执行关闭引导路由
                await functional_route_manager.execute_close_guides(page, "kuaishou")

                deadline = asyncio.get_event_loop().time() + 12
                while not api_videos and asyncio.get_event_loop().time() < deadline:
                    await page.wait_for_timeout(500)

                try:
                    await page.wait_for_selector(".video-item, .works-manage", timeout=WAIT_TIMEOUT)
                except PlaywrightTimeoutError:
                    try:
                        debug_path = LOG_DIR / f"kuaishou_collect_timeout_{int(datetime.now().timestamp())}.png"
                        await page.screenshot(path=str(debug_path), full_page=True)
                    except Exception:
                        pass
                    return {"success": False, "error": "Timeout waiting for video list"}

                dom_videos = await self._collect_with_scroll(
                        page,
                        """
                        () => {
                        const hashText = (text) => {
                            let hash = 0;
                            for (let i = 0; i < text.length; i += 1) {
                                hash = ((hash << 5) - hash) + text.charCodeAt(i);
                                hash |= 0;
                            }
                            return Math.abs(hash).toString(16);
                        };
                        const parseMetric = (text) => {
                            const raw = String(text || '').replace(/,/g, '').trim();
                            const match = raw.match(/([0-9]+(?:\\.[0-9]+)?)/);
                            if (!match) return 0;
                            let value = Number(match[1]);
                            if (raw.includes('万')) value *= 10000;
                            return Math.round(value);
                        };
                        const pickCover = (item) => {
                            const img = item.querySelector('.video-item__cover__img, img[src*="yximgs"], img[src*="wsukwai"]');
                            return img?.src || '';
                        };
                            const pickId = (item, title, publishTime, duration) => {
                                const attrId = item.getAttribute('data-photo-id') || item.getAttribute('data-id') || item.getAttribute('photoid') || '';
                                if (attrId) return attrId;
                                const href = item.querySelector('a[href*="/short-video/"], a[href*="/detail/"], a[href*="photoId="]')?.href || '';
                                const hrefMatch = href.match(/(?:short-video\\/|detail\\/|photoId=)([A-Za-z0-9_-]{6,})/);
                                if (hrefMatch) return hrefMatch[1];
                                const html = item.innerHTML || '';
                                const match = html.match(/(?:photoId|photo_id|photoIdStr|photo_id_str)["'=:\\s]+([A-Za-z0-9_-]{6,})/);
                                if (match) return match[1];
                            return `ks_dom_${hashText(`${title}|${publishTime}|${duration}`)}`;
                        };
                        const items = document.querySelectorAll('.video-item');
                        return Array.from(items).map((item, index) => {
                            const title = (item.querySelector('.video-item__detail__row__title')?.innerText || '').trim();
                            const labels = Array.from(item.querySelectorAll('.video-item__detail__row__label')).map(l => l.innerText);
                            const publishTime = (item.querySelector('.video-item__detail__row__date, .video-item__detail__row__time')?.innerText || '').trim();
                            const status = (item.querySelector('.video-item__detail__row__status')?.innerText || '').trim();
                            const coverUrl = pickCover(item);
                            const duration = (item.querySelector('.video-item__cover__duration')?.innerText || '').trim();
                            const videoId = pickId(item, title, publishTime, duration);
                            return {
                                index,
                                video_id: videoId,
                                title,
                                cover_url: coverUrl,
                                publish_time: publishTime,
                                duration,
                                status,
                                play_count: parseMetric(labels[0]),
                                comment_count: parseMetric(labels[1]),
                                like_count: parseMetric(labels[2]),
                                share_count: 0,
                                collect_count: 0
                            };
                        }).filter(v => v.title || v.cover_url || v.publish_time);
                        }
                        """,
                    )

                videos = self._merge_kuaishou_videos(api_videos, dom_videos)

                if any(self._is_synthetic_video_id(video.get("video_id")) for video in videos):
                    print("[Kuaishou] Synthetic ids found, trying click-to-detail recovery...")
                    recovered_videos = await self._try_recover_video_ids(
                        "Kuaishou",
                        self._collect_kuaishou_ids_by_click(page, max_items=min(len(videos), 5)),
                    )
                    self._merge_recovered_ids(videos, recovered_videos)

                saved_count = 0
                saved_videos: List[Dict[str, Any]] = []
                for video in videos:
                    if video.get("video_id") and not self._is_synthetic_video_id(video.get("video_id")):
                        self.save_video_data(account_id, "kuaishou", video)
                        saved_count += 1
                        saved_videos.append(video)

                if saved_count > 0:
                    deleted_count = self._cleanup_missing_videos_after_success(account_id, "kuaishou", saved_videos)
                    print(f"[Kuaishou] Collected {saved_count} videos")
                    return {"success": True, "count": saved_count, "videos": videos, "deleted_stale": deleted_count}
                
                # Fallback to click-to-detail if no IDs found
                print("[Kuaishou] No ids from DOM, trying click-to-detail fallback...")
                click_videos = await self._try_recover_video_ids(
                    "Kuaishou",
                    self._collect_kuaishou_ids_by_click(page, max_items=5),
                )
                click_saved = 0
                click_saved_videos: List[Dict[str, Any]] = []
                for video in click_videos:
                    if video.get("video_id"):
                        self.save_video_data(account_id, "kuaishou", video)
                        click_saved += 1
                        click_saved_videos.append(video)
                
                if click_saved > 0:
                    deleted_count = self._cleanup_missing_videos_after_success(account_id, "kuaishou", click_saved_videos)
                    return {"success": True, "count": click_saved, "videos": click_videos, "deleted_stale": deleted_count}

                return {"success": False, "error": "No videos found"}

            except PlaywrightTimeoutError:
                return {"success": False, "error": "Timeout waiting for video list"}
            except Exception as e:  # noqa: BLE001
                print(f"[Kuaishou] Collect failed: {e}")
                return {"success": False, "error": str(e)}
            finally:
                await browser.close()

    async def collect_xiaohongshu_data(self, cookie_file: str, account_id: str) -> Dict[str, Any]:
        """Collect Xiaohongshu videos for the given account."""
        print("[XHS] Start collecting data...")

        cookie_path = self._resolve_cookie_path(cookie_file)
        if not cookie_path.exists():
            return {"success": False, "error": "Cookie file not found"}

        try:
            network = self._resolve_collection_network(account_id, "xiaohongshu")
        except Exception as exc:
            logger.error(f"[XHS Collector] account={account_id} network resolution failed: {exc}")
            return {"success": False, "error": str(exc), "network_mode": "network_error"}

        async with async_playwright() as p:
            launch_args = self._build_network_launch_args(network)

            browser = await p.chromium.launch(**launch_args)
            context = await browser.new_context(
                storage_state=cookie_path,
                user_agent=DEFAULT_UA,
                viewport={"width": 1366, "height": 768},
                ignore_https_errors=True,
            )
            page = await context.new_page()
            api_notes: List[Dict[str, Any]] = []
            api_seen_ids: set[str] = set()

            async def capture_xhs_posted(response: Any) -> None:
                try:
                    if "/api/galaxy/v2/creator/note/user/posted" not in response.url:
                        return
                    if response.request.method.upper() != "GET":
                        return
                    payload = await response.json()
                except Exception:
                    try:
                        payload = json.loads(await response.text())
                    except Exception:
                        return
                parsed = self._parse_xhs_note_payload(payload)
                if not parsed:
                    return
                for note in parsed:
                    note_id = str(note.get("video_id") or "").strip()
                    if note_id:
                        if note_id in api_seen_ids:
                            continue
                        api_seen_ids.add(note_id)
                    api_notes.append(note)
                logger.info(f"[XHS] Captured {len(parsed)} notes from posted API")

            page.on("response", lambda response: asyncio.create_task(capture_xhs_posted(response)))

            try:
                manager_url = "https://creator.xiaohongshu.com/new/note-manager"
                try:
                    await page.goto(
                        manager_url,
                        wait_until="domcontentloaded",
                        timeout=WAIT_TIMEOUT,
                    )
                except Exception as first_goto_error:
                    logger.warning(f"[XHS] First note-manager goto failed, retrying once: {first_goto_error}")
                    await page.wait_for_timeout(1500)
                    await page.goto(
                        manager_url,
                        wait_until="domcontentloaded",
                        timeout=WAIT_TIMEOUT,
                    )
                try:
                    await page.wait_for_load_state("networkidle", timeout=15000)
                except PlaywrightTimeoutError:
                    pass

                if "login" in page.url:
                    return {"success": False, "error": "Login expired"}

                try:
                    await functional_route_manager.execute_close_guides(page, "xiaohongshu")
                except Exception:
                    pass

                deadline = asyncio.get_event_loop().time() + 12
                while not api_notes and asyncio.get_event_loop().time() < deadline:
                    await page.wait_for_timeout(500)

                try:
                    await page.wait_for_selector(
                        ".note-card, .note-item, .content-card, [data-note-id], [data-id]",
                        timeout=WAIT_TIMEOUT,
                    )
                except PlaywrightTimeoutError:
                    pass

                dom_videos = await self._collect_with_scroll(
                    page,
                    """
                    () => {
                        const parseCount = (raw) => {
                            const text = String(raw || '').replace(/,/g, '').trim();
                            if (!text || text === '-' || text === '--') return 0;
                            const match = text.match(/([\\d.]+)/);
                            if (!match) return 0;
                            let value = Number(match[1]);
                            if (Number.isNaN(value)) return 0;
                            if (text.includes('亿')) value *= 100000000;
                            if (text.includes('万')) value *= 10000;
                            return Math.round(value);
                        };
                        const hashText = (text) => {
                            let hash = 2166136261;
                            for (let i = 0; i < text.length; i += 1) {
                                hash ^= text.charCodeAt(i);
                                hash = Math.imul(hash, 16777619);
                            }
                            return (hash >>> 0).toString(16);
                        };
                        const backgroundUrl = (node) => {
                            const bgNode = node.querySelector('.media-bg, [class*="media-bg"]');
                            const bg = bgNode ? window.getComputedStyle(bgNode).backgroundImage : '';
                            const match = bg.match(/url\\(["']?(.*?)["']?\\)/);
                            return match ? match[1] : '';
                        };
                        const noteIdFromImpression = (node) => {
                            const raw = node.getAttribute('data-impression') || '';
                            if (!raw) return '';
                            try {
                                const data = JSON.parse(raw.replace(/&quot;/g, '"'));
                                return data?.noteTarget?.value?.noteId || '';
                            } catch (error) {
                                const match = raw.match(/noteId&quot;:\\s*&quot;([^&]+)&quot;/) || raw.match(/"noteId"\\s*:\\s*"([^"]+)"/);
                                return match ? match[1] : '';
                            }
                        };

                        const items = document.querySelectorAll('.note-card, .note-item, .content-card, [data-note-id], [data-id]');
                        return Array.from(items).map(item => {
                            const stats = Array.from(item.querySelectorAll('.note-card__stat span, [class*="stat"] span'))
                                .map(el => parseCount(el.textContent));
                            const titleEl =
                                item.querySelector('.note-card__title') ||
                                item.querySelector('.title, .note-title, .name') ||
                                item.querySelector('[class*="title"]');
                            const timeEl =
                                item.querySelector('.note-card__time') ||
                                item.querySelector('.publish-time, .time, .date, .time-text') ||
                                item.querySelector('[class*="time"]');
                            const coverUrl = item.querySelector('img.content, img')?.src || backgroundUrl(item);
                            const title = titleEl?.textContent?.trim() || '';
                            const publishTime = timeEl?.textContent?.trim() || '';
                            const id =
                                noteIdFromImpression(item) ||
                                item.getAttribute('data-note-id') ||
                                item.getAttribute('data-id') ||
                                '';
                            const fallbackId = `xhs_dom_${hashText(`${title}|${publishTime}|${coverUrl}`)}`;
                            return {
                                video_id: id || fallbackId,
                                title,
                                cover_url: coverUrl,
                                play_count: stats[0] || 0,
                                comment_count: stats[1] || 0,
                                like_count: stats[2] || 0,
                                collect_count: stats[3] || 0,
                                share_count: stats[4] || 0,
                                publish_time: publishTime
                            };
                        }).filter(v => v.video_id && v.title);
                    }
                    """,
                    max_rounds=40,
                    wait_ms=1200,
                )

                videos = self._merge_xhs_videos(api_notes, dom_videos)

                saved_count = 0
                saved_videos: List[Dict[str, Any]] = []
                for video in videos:
                    if video.get("video_id"):
                        self.save_video_data(account_id, "xiaohongshu", video)
                        saved_count += 1
                        saved_videos.append(video)

                print(f"[XHS] Collected {saved_count} videos")
                if saved_count > 0:
                    deleted_count = self._cleanup_missing_videos_after_success(account_id, "xiaohongshu", saved_videos)
                    return {"success": True, "count": saved_count, "videos": videos, "deleted_stale": deleted_count}
                return {"success": False, "error": "No XHS works found (layout changed or account has no works)", "videos": videos}

            except PlaywrightTimeoutError:
                try:
                    await page.screenshot(path=LOG_DIR / f"xhs_collect_timeout_{now_beijing_naive().strftime('%Y%m%d_%H%M%S')}.png")
                except Exception:
                    pass
                return {"success": False, "error": "Timeout waiting for content list (login expired or layout changed)"}
            except Exception as e:  # noqa: BLE001
                print(f"[XHS] Collect failed: {e}")
                try:
                    await page.screenshot(path=LOG_DIR / f"xhs_collect_error_{now_beijing_naive().strftime('%Y%m%d_%H%M%S')}.png")
                except Exception:
                    pass
                return {"success": False, "error": str(e)}
            finally:
                await browser.close()

    async def collect_douyin_data(self, cookie_file: str, account_id: str) -> Dict[str, Any]:
        """
        Collect Douyin videos for the given account.

        Collection Strategy:
        1. Try API method first (faster, but requires specific headers/cookies)
        2. Fall back to page DOM extraction
        3. Final fallback: click each item to get video_id from detail page URL

        Known Issues:
        - API method fails with "Url doesn't match" (requires additional auth headers)
        - Detail page is SPA-based, title/stats selectors may not match dynamic content
        - Click method only gets video_id reliably, title/stats often empty
        """
        print("[Douyin] Start collecting data...")

        cookie_path = self._resolve_cookie_path(cookie_file)
        if not cookie_path.exists():
            return {"success": False, "error": "Cookie file not found"}

        # Prefer API crawling for speed and stability
        api_result = await self.collect_douyin_data_api(cookie_file, account_id)
        if api_result.get("success") and api_result.get("count", 0) > 0:
            return api_result
        else:
            # success=true but count=0 is a common case; still fallback
            print(f"[Douyin] API collect failed, fallback to page: {api_result.get('error')}")

        async with async_playwright() as p:
            try:
                network = self._resolve_collection_network(account_id, "douyin")
            except Exception as exc:
                logger.error(f"[Douyin Collector] account={account_id} network resolution failed: {exc}")
                return {"success": False, "error": str(exc), "network_mode": "network_error"}
            browser = await p.chromium.launch(**self._build_network_launch_args(network))
            context = await browser.new_context(
                storage_state=cookie_path,
                user_agent=DEFAULT_UA,
                viewport={"width": 1366, "height": 768},
            )
            page = await context.new_page()
            captured_awemes: List[Dict[str, Any]] = []

            async def capture_work_list(response):
                if "/janus/douyin/creator/pc/work_list" not in response.url:
                    return
                try:
                    payload = await response.json()
                except Exception:
                    try:
                        payload = json.loads(await response.text())
                    except Exception:
                        return
                awemes = payload.get("aweme_list") if isinstance(payload, dict) else []
                if isinstance(awemes, list):
                    captured_awemes.extend([item for item in awemes if isinstance(item, dict)])

            page.on("response", lambda response: asyncio.create_task(capture_work_list(response)))

            try:
                await page.goto(
                    "https://creator.douyin.com/creator-micro/content/manage",
                    wait_until="domcontentloaded",
                    timeout=WAIT_TIMEOUT,
                )
                try:
                    await page.wait_for_load_state("networkidle", timeout=15000)
                except PlaywrightTimeoutError:
                    pass
                await self._close_douyin_popups(page)

                if "login" in page.url or "passport" in page.url:
                    return {"success": False, "error": "Login expired"}

                # 执行关闭引导路由
                await functional_route_manager.execute_close_guides(page, "douyin")

                deadline = asyncio.get_event_loop().time() + 12
                while not captured_awemes and asyncio.get_event_loop().time() < deadline:
                    await page.wait_for_timeout(500)

                await page.wait_for_selector(
                    "a[href*='/creator-micro/work-management/work-detail/'], "
                    "div[class*='video-card-info'], "
                    "div[class*='video-card-'], "
                    "[data-row-key], [data-id], .semi-table-row",
                    timeout=WAIT_TIMEOUT,
                )

                if captured_awemes:
                    videos = []
                    for item in captured_awemes:
                        stats = item.get("statistics") if isinstance(item.get("statistics"), dict) else {}
                        cover = item.get("Cover") if isinstance(item.get("Cover"), dict) else {}
                        cover_urls = cover.get("url_list") if isinstance(cover.get("url_list"), list) else []
                        create_time = item.get("create_time")
                        publish_time = ""
                        try:
                            publish_time = datetime.fromtimestamp(int(create_time)).strftime("%Y-%m-%d %H:%M:%S")
                        except Exception:
                            publish_time = ""
                        aweme_id = item.get("aweme_id") or item.get("item_id") or ""
                        videos.append({
                            "video_id": str(aweme_id),
                            "title": (item.get("desc") or item.get("item_title") or "").strip(),
                            "cover_url": cover_urls[0] if cover_urls else "",
                            "publish_time": publish_time,
                            "duration": str(item.get("duration") or ""),
                            "play_count": stats.get("play_count") or 0,
                            "like_count": stats.get("digg_count") or 0,
                            "comment_count": stats.get("comment_count") or 0,
                            "share_count": stats.get("share_count") or stats.get("forward_count") or 0,
                            "collect_count": stats.get("collect_count") or 0,
                            "raw": item,
                        })
                else:
                    # 优先使用功能路由抓取 (DY_VIDEO_LIST)
                    videos = await functional_route_manager.run_scraper(page, "douyin", "DY_VIDEO_LIST")

                if not videos:
                    # 备选提取逻辑
                    videos = await self._collect_with_scroll(
                        page,
                        """
                        () => {
                            const parseCount = (raw) => {
                                const text = String(raw || '').replace(/,/g, '').trim();
                                if (!text || text === '-' || text === '--') return 0;
                                const match = text.match(/([\\d.]+)/);
                                if (!match) return 0;
                                let value = Number(match[1]);
                                if (Number.isNaN(value)) return 0;
                                if (text.includes('亿')) value *= 100000000;
                                if (text.includes('万')) value *= 10000;
                                return Math.round(value);
                            };
                            const normalizeDate = (text) => {
                                const match = String(text || '').match(/(20\\d{2})年(\\d{1,2})月(\\d{1,2})日\\s*(\\d{1,2}):(\\d{2})/);
                                if (!match) return '';
                                const [, year, month, day, hour, minute] = match;
                                return `${year}-${month.padStart(2, '0')}-${day.padStart(2, '0')} ${hour.padStart(2, '0')}:${minute}:00`;
                            };
                            const hashText = (text) => {
                                let hash = 2166136261;
                                for (let i = 0; i < text.length; i += 1) {
                                    hash ^= text.charCodeAt(i);
                                    hash = Math.imul(hash, 16777619);
                                }
                                return (hash >>> 0).toString(16);
                            };
                            const backgroundUrl = (node) => {
                                const cover = node.querySelector('[class*="video-card-cover"]');
                                const bg = cover ? window.getComputedStyle(cover).backgroundImage : '';
                                const match = bg.match(/url\\(["']?(.*?)["']?\\)/);
                                return match ? match[1] : '';
                            };
                            const cardNodes = Array.from(document.querySelectorAll('div[class*="video-card-"]'))
                                .filter(node => {
                                    const cls = String(node.className || '');
                                    const text = node.innerText || '';
                                    return cls.includes('video-card-')
                                        && !cls.includes('video-card-content')
                                        && !cls.includes('video-card-cover')
                                        && !cls.includes('video-card-info')
                                        && text.includes('播放')
                                        && text.includes('点赞')
                                        && node.querySelector('[class*="info-title-text"]');
                                });

                            return cardNodes.map(node => {
                                const text = node.innerText || '';
                                const id =
                                    node.getAttribute('data-row-key') ||
                                    node.getAttribute('data-id') ||
                                    node.querySelector('[data-row-key]')?.getAttribute('data-row-key') ||
                                    node.querySelector('[data-id]')?.getAttribute('data-id') ||
                                    '';
                                const titleEl =
                                    node.querySelector('[class*="info-title-text"]') ||
                                    node.querySelector('.video-title') ||
                                    node.querySelector('[class*="video-title"]') ||
                                    node.querySelector('[class*="work-title"]') ||
                                    node.querySelector('[class*="title"]');
                                const title = titleEl
                                    ? titleEl.textContent.replace(/编辑作品.*$/, '').trim()
                                    : '';
                                const publishTime = normalizeDate(text);
                                const coverUrl = backgroundUrl(node);
                                const durationMatch = text.match(/\\b\\d{1,2}:\\d{2}\\b/);
                                const metricMap = {};
                                node.querySelectorAll('[class*="metric-item"]').forEach(item => {
                                    const label = item.querySelector('[class*="metric-label"]')?.textContent?.trim() || '';
                                    const value = item.querySelector('[class*="metric-value"]')?.textContent?.trim() || '';
                                    if (label) metricMap[label] = parseCount(value);
                                });
                                const source = `${id}|${title}|${publishTime}|${durationMatch ? durationMatch[0] : ''}`;
                                const videoId = id || `dy_dom_${hashText(source)}`;
                                return {
                                    video_id: videoId,
                                    title,
                                    cover_url: coverUrl,
                                    publish_time: publishTime,
                                    duration: durationMatch ? durationMatch[0] : '',
                                    play_count: metricMap['播放'] || 0,
                                    like_count: metricMap['点赞'] || 0,
                                    comment_count: metricMap['评论'] || 0,
                                    share_count: metricMap['分享'] || 0,
                                    collect_count: metricMap['收藏'] || 0
                                };
                            }).filter(v => v.video_id && v.title);
                        }
                        """
                    )

                if any(self._is_synthetic_video_id(video.get("video_id")) for video in videos):
                    print("[Douyin] Synthetic ids found, trying click-to-detail recovery...")
                    recovered_videos = await self._try_recover_video_ids(
                        "Douyin",
                        self._collect_douyin_ids_by_click(page, max_items=min(len(videos), 5)),
                    )
                    self._merge_recovered_ids(videos, recovered_videos)

                saved_count = 0
                saved_videos: List[Dict[str, Any]] = []
                for video in videos:
                    if video.get("video_id") and not self._is_synthetic_video_id(video.get("video_id")):
                        self.save_video_data(account_id, "douyin", video)
                        saved_count += 1
                        saved_videos.append(video)

                if saved_count > 0:
                    deleted_count = self._cleanup_missing_videos_after_success(account_id, "douyin", saved_videos)
                    print(f"[Douyin] Page collect finished: {saved_count} videos")
                    return {"success": True, "count": saved_count, "videos": videos, "deleted_stale": deleted_count}

                # Fallback: click each video card to navigate to work-detail page and extract ID from URL.
                print("[Douyin] No ids from DOM, trying click-to-detail fallback...")
                click_videos = await self._collect_douyin_ids_by_click(page, max_items=50)
                click_saved = 0
                click_saved_videos: List[Dict[str, Any]] = []
                for video in click_videos:
                    if video.get("video_id"):
                        self.save_video_data(account_id, "douyin", video)
                        click_saved += 1
                        click_saved_videos.append(video)

                if click_saved > 0:
                    deleted_count = self._cleanup_missing_videos_after_success(account_id, "douyin", click_saved_videos)
                    print(f"[Douyin] Collected {click_saved} videos (click fallback)")
                    return {"success": True, "count": click_saved, "videos": click_videos, "deleted_stale": deleted_count}

                return {"success": False, "error": "No work ids found (layout changed?)"}

            except PlaywrightTimeoutError:
                try:
                    await page.screenshot(path=LOG_DIR / f"douyin_timeout_{now_beijing_naive().strftime('%Y%m%d_%H%M%S')}.png")
                except Exception:
                    pass
                return {"success": False, "error": "Timeout waiting for video list (login expired or layout changed)"}
            except Exception as e:  # noqa: BLE001
                print(f"[Douyin] Collect failed: {e}")
                try:
                    await page.screenshot(path=LOG_DIR / f"douyin_error_{now_beijing_naive().strftime('%Y%m%d_%H%M%S')}.png")
                except Exception:
                    pass
                return {"success": False, "error": str(e)}
            finally:
                await browser.close()

    async def _close_douyin_popups(self, page: Page) -> None:
        """Best-effort close of Douyin newbie popups that block clicks."""
        selectors = [
            "button:has-text('我知道了')",
            "button:has-text('知道了')",
            "button:has-text('跳过')",
            "[role='dialog'] button:has-text('我知道了')",
            "[aria-label='关闭']",
            "[aria-label='close']",
        ]
        for _ in range(6):
            closed = False
            for sel in selectors:
                try:
                    btn = page.locator(sel).first
                    if await btn.count() > 0 and await btn.is_visible():
                        await btn.click()
                        await page.wait_for_timeout(250)
                        closed = True
                        break
                except Exception:
                    continue
            if not closed:
                return

    async def _collect_douyin_ids_by_click(self, page: Page, max_items: int = 50) -> List[Dict[str, Any]]:
        """
        Extract Douyin work_id by clicking items in content manage list.
        The work detail URL looks like:
          https://creator.douyin.com/creator-micro/work-management/work-detail/<work_id>?...
        """
        manage_url = "https://creator.douyin.com/creator-micro/content/manage"
        work_re = re.compile(r"/creator-micro/work-management/work-detail/(\d+)")

        def parse_work_id(url: str) -> str:
            m = work_re.search(url or "")
            return m.group(1) if m else ""

        # Fast path: if there are links with href, parse directly without navigation.
        ids: List[str] = []
        try:
            link_loc = page.locator("a[href*='/creator-micro/work-management/work-detail/']")
            link_count = await link_loc.count()
            for i in range(min(link_count, max_items)):
                href = await link_loc.nth(i).get_attribute("href")
                work_id = parse_work_id(href or "")
                if work_id:
                    ids.append(work_id)
        except Exception:
            ids = []

        if ids:
            uniq = []
            seen = set()
            for wid in ids:
                if wid in seen:
                    continue
                seen.add(wid)
                uniq.append(wid)
            return [{"video_id": wid, "title": "", "cover_url": ""} for wid in uniq]

        results: List[Dict[str, Any]] = []
        seen_ids = set()

        # UI path: click card info area to open detail page, then parse URL for work_id.
        # User-provided XPath points to `div.video-card-info-*`.
        card_selectors = [
            "div[class*='video-card-info']",
            "div[class*='video-card-content'] div[class*='video-card-info']",
            ".video-card-info-aglKIQ",
        ]

        cards = None
        for sel in card_selectors:
            loc = page.locator(sel)
            try:
                if await loc.count() > 0:
                    cards = loc
                    break
            except Exception:
                continue

        if cards is None:
            return []

        count = await cards.count()
        for idx in range(min(count, max_items)):
            detail_page = page
            try:
                await self._close_douyin_popups(page)
                item = cards.nth(idx)
                await item.scroll_into_view_if_needed()
                # Some layouts open detail in a new tab; handle both.
                try:
                    async with page.expect_popup(timeout=1500) as popup_info:
                        await item.click()
                    detail_page = await popup_info.value
                except PlaywrightTimeoutError:
                    await item.click()

                # Poll URL until it becomes a work-detail page.
                work_id = ""
                for _ in range(20):  # ~10s
                    work_id = parse_work_id(detail_page.url)
                    if work_id:
                        break
                    await detail_page.wait_for_timeout(500)

                if work_id and work_id not in seen_ids:
                    seen_ids.add(work_id)
                    # Try scraping stats on detail page
                    stats = {"video_id": work_id, "title": "", "cover_url": "", "play_count": 0, "like_count": 0, "comment_count": 0, "share_count": 0}  # ✅ Standardized
                    try:
                        # Wait for page to stabilize
                        await detail_page.wait_for_load_state("domcontentloaded", timeout=5000)

                        # Try multiple selectors for title
                        title_selectors = [
                            "textarea[placeholder*='添加标题']",  # 编辑框
                            "input[placeholder*='标题']",
                            ".title-input",
                            "[class*='title-input']",
                            "h1",
                            ".video-title",
                            "[class*='video-title']",
                            "[class*='work-title']"
                        ]

                        for sel in title_selectors:
                            try:
                                title_loc = detail_page.locator(sel).first
                                if await title_loc.count() > 0:
                                    title_text = await title_loc.input_value() if 'textarea' in sel or 'input' in sel else await title_loc.inner_text()
                                    if title_text and title_text.strip():
                                        stats["title"] = title_text.strip()
                                        break
                            except: continue

                        # Try multiple selectors for stats
                        stat_selectors = [
                            "[class*='data-card']",
                            "[class*='work-data']",
                            "[class*='data-item']",
                            ".data-list",
                            "[class*='stat']"
                        ]

                        data_items = []
                        for sel in stat_selectors:
                            try:
                                items = await detail_page.locator(sel).all()
                                if items:
                                    data_items = items
                                    break
                            except: continue

                        for item in data_items:
                            try:
                                text = await item.inner_text()
                                # 提取数字 (支持万、亿等单位)
                                val = 0
                                if '万' in text:
                                    num_m = re.search(r'([\d.]+)万', text)
                                    if num_m: val = int(float(num_m.group(1)) * 10000)
                                elif '亿' in text:
                                    num_m = re.search(r'([\d.]+)亿', text)
                                    if num_m: val = int(float(num_m.group(1)) * 100000000)
                                else:
                                    val_m = re.search(r'(\d+)', text.replace(',', ''))
                                    val = int(val_m.group(1)) if val_m else 0

                                # ✅ Standardized field names
                                if "播放" in text or "观看" in text: stats["play_count"] = val
                                elif "点赞" in text: stats["like_count"] = val
                                elif "评论" in text: stats["comment_count"] = val
                                elif "分享" in text or "转发" in text: stats["share_count"] = val
                            except: pass

                        logger.debug(f"Scraped douyin video {work_id}: {stats['title'][:30] if stats['title'] else 'NO_TITLE'}, play_count={stats['play_count']}")  # ✅ Updated log
                    except Exception as e:
                        logger.warning(f"Failed to scrape stats for {work_id}: {e}")
                    results.append(stats)

            except Exception:
                pass
            finally:
                if detail_page is not page:
                    try:
                        await detail_page.close()
                    except Exception:
                        pass
                # Return to manage page for next item
                try:
                    await page.goto(manage_url, timeout=WAIT_TIMEOUT)
                    await page.wait_for_load_state("networkidle")
                    await self._close_douyin_popups(page)
                except Exception:
                    pass

        return results

    async def collect_channels_data(self, cookie_file: str, account_id: str) -> Dict[str, Any]:
        """Collect WeChat Channels videos for the given account."""
        print("[Channels] Start collecting data...")

        cookie_path = self._resolve_cookie_path(cookie_file)
        if not cookie_path.exists():
            return {"success": False, "error": "Cookie file not found"}

        try:
            network = self._resolve_collection_network(account_id, "channels")
        except Exception as exc:
            logger.error(f"[Channels Collector] account={account_id} network resolution failed: {exc}")
            return {"success": False, "error": str(exc), "network_mode": "network_error"}

        async with async_playwright() as p:
            launch_args = self._build_network_launch_args(network)
            browser = await p.chromium.launch(**launch_args)
            context = await browser.new_context(
                storage_state=cookie_path,
                user_agent=DEFAULT_UA,
                viewport={"width": 1366, "height": 768},
            )
            page = await context.new_page()
            captured_items: List[Dict[str, Any]] = []

            async def capture_post_list(response):
                if "/post/post_list" not in response.url:
                    return
                try:
                    payload = await response.json()
                except Exception:
                    try:
                        payload = json.loads(await response.text())
                    except Exception:
                        return
                data = payload.get("data") if isinstance(payload, dict) else {}
                items = data.get("list") if isinstance(data, dict) else []
                if isinstance(items, list):
                    captured_items.extend([item for item in items if isinstance(item, dict)])

            page.on("response", lambda response: asyncio.create_task(capture_post_list(response)))

            try:
                await page.goto("https://channels.weixin.qq.com/platform/post/list", timeout=30000, wait_until="commit")

                if "login" in page.url:
                    return {"success": False, "error": "Login expired"}

                deadline = asyncio.get_event_loop().time() + max(WAIT_TIMEOUT / 1000, 20)
                while not captured_items and asyncio.get_event_loop().time() < deadline:
                    await page.wait_for_timeout(1000)

                if not captured_items:
                    return {"success": False, "error": "Timeout waiting for Channels post_list API"}

                videos = []
                for item in captured_items:
                    desc = item.get("desc") if isinstance(item.get("desc"), dict) else {}
                    media_list = desc.get("media") if isinstance(desc.get("media"), list) else []
                    first_media = media_list[0] if media_list and isinstance(media_list[0], dict) else {}
                    create_time = item.get("createTime")
                    publish_time = ""
                    try:
                        publish_time = datetime.fromtimestamp(int(create_time)).strftime("%Y-%m-%d %H:%M:%S")
                    except Exception:
                        publish_time = ""
                    videos.append({
                        "video_id": item.get("objectId") or item.get("exportId") or item.get("objectNonce") or "",
                        "title": desc.get("description") or desc.get("shortTitle") or "",
                        "cover_url": first_media.get("coverUrl") or first_media.get("thumbUrl") or "",
                        "publish_time": publish_time,
                        "play_count": item.get("readCount") or 0,
                        "like_count": item.get("likeCount") or 0,
                        "comment_count": item.get("commentCount") or 0,
                        "share_count": item.get("forwardCount") or 0,
                        "collect_count": item.get("favCount") or 0,
                        "raw": item,
                    })

                saved_count = 0
                saved_videos: List[Dict[str, Any]] = []
                for video in videos:
                    if video.get("video_id"):
                        self.save_video_data(account_id, "channels", video)
                        saved_count += 1
                        saved_videos.append(video)

                print(f"[Channels] Collected {saved_count} videos")
                deleted_count = self._cleanup_missing_videos_after_success(account_id, "channels", saved_videos) if saved_count > 0 else 0
                return {"success": True, "count": saved_count, "videos": videos, "deleted_stale": deleted_count}

            except PlaywrightTimeoutError:
                return {"success": False, "error": "Timeout waiting for post list (login expired or layout changed)"}
            except Exception as e:  # noqa: BLE001
                print(f"[Channels] Collect failed: {e}")
                return {"success": False, "error": str(e)}
            finally:
                await browser.close()

    async def _collect_kuaishou_ids_by_click(self, page: Page, max_items: int = 50) -> List[Dict[str, Any]]:
        """
        Extract Kuaishou photoId by clicking items in management list.
        The work detail URL usually matches:
          https://cp.kuaishou.com/article/manage/video/detail/<photoId>
        """
        manage_url = "https://cp.kuaishou.com/article/manage/video"
        photo_re = re.compile(r"/detail/([^/?#]+)")

        def parse_photo_id(url: str) -> str:
            m = photo_re.search(url or "")
            return m.group(1) if m else ""

        results: List[Dict[str, Any]] = []
        seen_ids = set()

        # Selection of work items
        card_selectors = [
            ".video-item",
            ".content-item",
            "[class*='item-wrapper']",
            "[class*='content-card']"
        ]

        cards = None
        for sel in card_selectors:
            loc = page.locator(sel)
            try:
                if await loc.count() > 0:
                    cards = loc
                    break
            except Exception:
                continue

        if cards is None:
            return []

        count = await cards.count()
        for idx in range(min(count, max_items)):
            detail_page = page
            try:
                item = cards.nth(idx)
                await item.scroll_into_view_if_needed()
                
                # Try clicking the item
                try:
                    async with page.expect_popup(timeout=2000) as popup_info:
                        await item.click()
                    detail_page = await popup_info.value
                except PlaywrightTimeoutError:
                    await item.click()

                # Poll URL for photoId
                photo_id = ""
                for _ in range(20):
                    photo_id = parse_photo_id(detail_page.url)
                    if photo_id:
                        break
                    await detail_page.wait_for_timeout(500)

                if photo_id and photo_id not in seen_ids:
                    seen_ids.add(photo_id)
                    # Try to extract title/stats on the detail page if possible
                    stats = {"video_id": photo_id, "title": "", "cover_url": "", "play_count": 0, "like_count": 0, "comment_count": 0}
                    try:
                        title_el = detail_page.locator("h1, .video-title, [class*='title']").first
                        if await title_el.count() > 0:
                            stats["title"] = await title_el.inner_text()
                        
                        # Kuaishou detail stats
                        stats_el = await detail_page.locator(".data-num, [class*='data-item']").all()
                        for idx, s_el in enumerate(stats_el):
                            text = await s_el.inner_text()
                            val_m = re.search(r'(\d+)', text.replace(',', ''))
                            val = int(val_m.group(1)) if val_m else 0
                            # Guessing order if no text labels: play_count, like_count, comment_count
                            if idx == 0: stats["play_count"] = val
                            elif idx == 1: stats["like_count"] = val
                            elif idx == 2: stats["comment_count"] = val
                    except Exception as exc:
                        logger.debug(f"[Kuaishou] Failed to scrape detail stats for {photo_id}: {exc}")
                    
                    results.append(stats)

            except Exception as exc:
                logger.debug(f"[Kuaishou] Failed to recover photoId from item {idx}: {exc}")
            finally:
                if detail_page is not page:
                    try: await detail_page.close()
                    except: pass
                # Navigation back if needed
                if page.url != manage_url:
                    try:
                        await page.goto(manage_url, timeout=WAIT_TIMEOUT)
                        await page.wait_for_load_state("networkidle")
                    except: pass

        return results


    async def collect_tiktok_data(self, cookie_file: str, account_id: str) -> Dict[str, Any]:
        """Collect TikTok Studio works with saved browser state."""
        cookie_path = self._resolve_cookie_path(cookie_file)
        if not cookie_path.exists():
            return {"success": False, "error": f"Cookie file not found: {cookie_path}"}

        videos: List[Dict[str, Any]] = []
        studio_url = "https://www.tiktok.com/tiktokstudio/content"
        try:
            network = self._resolve_tiktok_collection_network(account_id)
        except Exception as exc:
            logger.error(f"[TikTok Collector] account={account_id} network resolution failed: {exc}")
            return {
                "success": False,
                "error": str(exc),
                "network_mode": "bound_proxy_error",
                "proxy_ip_id": "",
                "outbound_ip": "",
            }
        outbound_ip = ""

        async with async_playwright() as p:
            launch_args = self._build_launch_args()
            if network.get("proxy"):
                launch_args["proxy"] = network["proxy"]
            logger.info(
                f"[TikTok Collector] account={account_id} network={network.get('mode')} "
                f"proxy={(network.get('proxy') or {}).get('server') or '-'}"
            )
            try:
                browser = await p.chromium.launch(**launch_args)
            except Exception as exc:
                logger.error(f"[TikTok Collector] account={account_id} browser launch failed: {exc}")
                return {
                    "success": False,
                    "error": f"TikTok数据采集浏览器启动失败: {exc}",
                    "network_mode": network.get("mode"),
                    "proxy_ip_id": network.get("ip_id") or "",
                    "outbound_ip": "",
                }
            context_kwargs: Dict[str, Any] = {
                "storage_state": str(cookie_path),
                "user_agent": DEFAULT_UA,
                "viewport": {"width": 1366, "height": 768},
                "ignore_https_errors": True,
                "locale": "en-US",
            }
            context = await browser.new_context(**context_kwargs)
            page = await context.new_page()
            try:
                if network.get("mode") == "bound_proxy":
                    try:
                        outbound_ip = await self._verify_tiktok_collection_outbound_ip(
                            context,
                            network,
                            account_id,
                        )
                    except Exception as exc:
                        logger.error(f"[TikTok Collector] account={account_id} outbound verification failed: {exc}")
                        return {
                            "success": False,
                            "error": str(exc),
                            "network_mode": network.get("mode"),
                            "proxy_ip_id": network.get("ip_id") or "",
                            "outbound_ip": "",
                        }
                api_videos: List[Dict[str, Any]] = []

                async def capture_item_list_response(response: Any) -> None:
                    try:
                        if "/tiktok/creator/manage/item_list/v1/" not in response.url:
                            return
                        if response.request.method.upper() != "POST":
                            return
                        payload = await response.json()
                        parsed = self._parse_tiktok_item_list_payload(payload)
                        if parsed:
                            api_videos.extend(parsed)
                            logger.info(f"[TikTok] Captured {len(parsed)} videos from item_list/v1 API")
                    except Exception as exc:
                        logger.debug(f"[TikTok] Failed to parse item_list/v1 response: {exc}")

                page.on("response", lambda response: asyncio.create_task(capture_item_list_response(response)))

                await page.goto(studio_url, timeout=WAIT_TIMEOUT, wait_until="domcontentloaded")
                await asyncio.sleep(4)

                final_url = (page.url or "").lower()
                if "login" in final_url:
                    return {
                        "success": False,
                        "error": "TikTok login expired or redirected to login",
                        "network_mode": network.get("mode"),
                        "proxy_ip_id": network.get("ip_id") or "",
                        "outbound_ip": outbound_ip,
                    }

                for _ in range(30):
                    is_ready = await page.evaluate(
                        """() => {
                            const text = document.body.innerText || document.body.textContent || '';
                            return /Views|观看次数|Likes|赞|Comments|评论/.test(text)
                                && (/\\d{2}:\\d{2}/.test(text) || document.querySelectorAll('a[href*="/video/"]').length > 0);
                        }"""
                    )
                    if is_ready:
                        break
                    await asyncio.sleep(1)

                await page.evaluate(
                    """() => {
                        const texts = [
                            'Decline optional cookies',
                            'Allow all',
                            'Accept all',
                            '拒绝可选 Cookie',
                            '允许全部',
                            '全部接受',
                        ];
                        for (const button of Array.from(document.querySelectorAll('button'))) {
                            const text = (button.innerText || button.textContent || '').replace(/\\s+/g, ' ').trim();
                            if (texts.some((item) => text.includes(item))) {
                                button.click();
                                return true;
                            }
                        }
                        return false;
                    }"""
                )
                await asyncio.sleep(1)

                await page.evaluate(
                    """() => {
                        const candidates = [
                            document.scrollingElement,
                            document.documentElement,
                            document.body,
                            ...Array.from(document.querySelectorAll('*')).filter((el) => {
                                const rect = el.getBoundingClientRect();
                                return rect.width > 500 && rect.height > 300 && el.scrollHeight > el.clientHeight + 100;
                            }),
                        ].filter(Boolean);
                        for (const el of candidates) {
                            try { el.scrollTop = 0; } catch (_) {}
                        }
                    }"""
                )
                await asyncio.sleep(1)

                if api_videos:
                    videos = self._merge_tiktok_videos(api_videos, [])
                    logger.info(f"[TikTok] Using {len(videos)} item_list API videos, skip DOM fallback")
                    result = await self._save_tiktok_collected_videos(account_id, videos)
                    result.update(
                        network_mode=network.get("mode"),
                        proxy_ip_id=network.get("ip_id") or "",
                        outbound_ip=outbound_ip,
                    )
                    return result

                dom_videos = await page.evaluate(
                    """() => {
                        const normalize = (text) => (text || '').replace(/\\s+/g, ' ').trim();
                        const parseCount = (text) => {
                            const raw = normalize(text).toLowerCase().replace(/,/g, '');
                            const match = raw.match(/([0-9]+(?:\\.[0-9]+)?)/);
                            if (!match) return 0;
                            let value = Number(match[1]);
                            if (raw.includes('k')) value *= 1000;
                            if (raw.includes('m')) value *= 1000000;
                            if (raw.includes('w') || raw.includes('万')) value *= 10000;
                            return Math.round(value);
                        };
                        const isPrivatePrivacy = (text) => /^(Only me|Only you|Private|仅自己|私密)$/i.test(normalize(text));
                        const hashText = (text) => {
                            let hash = 0;
                            for (let i = 0; i < text.length; i += 1) {
                                hash = ((hash << 5) - hash + text.charCodeAt(i)) | 0;
                            }
                            return Math.abs(hash).toString(36);
                        };
                        const pickImage = (root) => {
                            const img = root.querySelector('img');
                            if (img) {
                                const src = img.currentSrc || img.src || img.getAttribute('src') || '';
                                if (src && !src.startsWith('blob:')) return src;
                            }
                            const video = root.querySelector('video[poster]');
                            if (video && video.poster && !video.poster.startsWith('blob:')) return video.poster;
                            const styled = Array.from(root.querySelectorAll('*')).find((el) => {
                                const bg = getComputedStyle(el).backgroundImage || '';
                                return bg.includes('url(') && !bg.includes('blob:');
                            });
                            if (styled) {
                                const bg = getComputedStyle(styled).backgroundImage || '';
                                const match = bg.match(/url\\(["']?(.*?)["']?\\)/);
                                if (match) return match[1];
                            }
                            return '';
                        };
                        const pickHref = (root) => {
                            const link = root.querySelector('a[href*="/video/"]') || (root.matches && root.matches('a[href*="/video/"]') ? root : null);
                            return link && link.href ? link.href : '';
                        };
                        const pickVideoId = (root, fallbackIndex) => {
                            const href = pickHref(root);
                            const hrefMatch = href.match(/\\/video\\/(\\d+)/);
                            if (hrefMatch) return hrefMatch[1];
                            const text = normalize(root.innerText || root.textContent || '');
                            const textMatch = text.match(/\\b(\\d{16,22})\\b/);
                            return textMatch ? textMatch[1] : `tk_dom_${fallbackIndex + 1}`;
                        };
                        const boxForDuration = (duration, durationIndex) => {
                            const candidates = Array.from(document.querySelectorAll('*')).filter((el) => {
                                const text = normalize(el.innerText || el.textContent || '');
                                if (text !== duration) return false;
                                const rect = el.getBoundingClientRect();
                                return rect.width > 5 && rect.height > 5;
                            });
                            let el = candidates[durationIndex];
                            if (!el) return null;
                            let best = el.getBoundingClientRect();
                            for (let depth = 0; depth < 8 && el && el.parentElement; depth += 1) {
                                const rect = el.parentElement.getBoundingClientRect();
                                if (rect.width >= 40 && rect.width <= 160 && rect.height >= 40 && rect.height <= 160) {
                                    best = rect;
                                }
                                if (rect.width > 220 || rect.height > 220) break;
                                el = el.parentElement;
                            }
                            return {
                                x: Math.max(0, best.x),
                                y: Math.max(0, best.y),
                                width: Math.max(1, Math.min(best.width, window.innerWidth - best.x)),
                                height: Math.max(1, Math.min(best.height, window.innerHeight - best.y)),
                            };
                        };
                        const rectToBox = (rect) => {
                            if (!rect || rect.width < 20 || rect.height < 20) return null;
                            return {
                                x: Math.max(0, rect.x),
                                y: Math.max(0, rect.y),
                                width: Math.max(1, Math.min(rect.width, window.innerWidth - rect.x)),
                                height: Math.max(1, Math.min(rect.height, window.innerHeight - rect.y)),
                            };
                        };
                        const pickThumbBox = (root) => {
                            const media = Array.from(root.querySelectorAll('img, video, canvas')).find((el) => {
                                const rect = el.getBoundingClientRect();
                                return rect.width >= 35 && rect.width <= 180 && rect.height >= 35 && rect.height <= 220;
                            });
                            if (media) return rectToBox(media.getBoundingClientRect());
                            const styled = Array.from(root.querySelectorAll('*')).find((el) => {
                                const rect = el.getBoundingClientRect();
                                const bg = getComputedStyle(el).backgroundImage || '';
                                return rect.width >= 35 && rect.width <= 180 && rect.height >= 35 && rect.height <= 220 && bg.includes('url(');
                            });
                            if (styled) return rectToBox(styled.getBoundingClientRect());
                            return null;
                        };
                        const normalizeDate = (line) => {
                            const text = normalize(line);
                            const now = new Date();
                            const pad = (n) => String(n).padStart(2, '0');
                            const months = {
                                jan: 1, feb: 2, mar: 3, apr: 4, may: 5, jun: 6,
                                jul: 7, aug: 8, sep: 9, oct: 10, nov: 11, dec: 12,
                            };
                            let match = text.match(/(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\\s+(\\d{1,2}),\\s*(?:(\\d{4}),\\s*)?/i);
                            if (match) return `${match[3] || now.getFullYear()}-${pad(months[match[1].slice(0, 3).toLowerCase()])}-${pad(match[2])}`;
                            match = text.match(/(\\d{4})[\\/\\-年](\\d{1,2})[\\/\\-月](\\d{1,2})/);
                            if (match) return `${match[1]}-${pad(match[2])}-${pad(match[3])}`;
                            match = text.match(/(\\d{1,2})[\\/\\-](\\d{1,2})/);
                            if (match) return `${now.getFullYear()}-${pad(match[1])}-${pad(match[2])}`;
                            match = text.match(/(\\d{1,2})月(\\d{1,2})日/);
                            if (match) return `${now.getFullYear()}-${pad(match[1])}-${pad(match[2])}`;
                            return '';
                        };
                        const pickTitleAndDate = (contentCell) => {
                            const text = contentCell ? (contentCell.innerText || contentCell.textContent || '') : '';
                            const lines = text.split(/\\n|\\r/).map(normalize).filter(Boolean);
                            let title = '';
                            let publishTime = '';
                            for (const line of lines) {
                                if (!publishTime && /\\d{1,4}[\\/\\-年]\\d{1,2}|\\d{1,2}月\\d{1,2}日|\\d{1,2}:\\d{2}/.test(line)) {
                                    publishTime = normalizeDate(line);
                                    continue;
                                }
                                if (!title && line.length > 1 && line.length <= 180 && !/^\\d{1,2}:\\d{2}$/.test(line)) {
                                    title = line;
                                }
                            }
                            return { title, publishTime };
                        };
                        const seen = new Set();
                        const out = [];
                        const pushVideo = (root, idx, fromTable = false) => {
                            const cells = Array.from(root.querySelectorAll(':scope > td, :scope > th, :scope > [role="cell"], :scope > [role="gridcell"]'));
                            const contentCell = cells[0] || root;
                            const { title, publishTime } = pickTitleAndDate(contentCell);
                            const provisionalVideoId = pickVideoId(root, idx);
                            const text = normalize(root.innerText || root.textContent || '');
                            const hasMeaningfulRow = text.length > 2 && (pickHref(root) || /\\d/.test(text) || title);
                            if (!hasMeaningfulRow) return;

                            let playCount = 0;
                            let likeCount = 0;
                            let commentCount = 0;
                            let collectCount = 0;
                            let shareCount = 0;
                            let privacyStatus = '';

                            if (fromTable && cells.length >= 5) {
                                // TikTok Studio content table: content/privacy/views/likes/comments/actions.
                                privacyStatus = normalize(cells[1]?.innerText || cells[1]?.textContent || '');
                                if (isPrivatePrivacy(privacyStatus)) return;
                                playCount = parseCount(cells[2]?.innerText || cells[2]?.textContent || '');
                                likeCount = parseCount(cells[3]?.innerText || cells[3]?.textContent || '');
                                commentCount = parseCount(cells[4]?.innerText || cells[4]?.textContent || '');
                            } else {
                                const lower = text.toLowerCase();
                                const numberParts = text.match(/[0-9][0-9,.]*(?:\\.\\d+)?\\s*[kKmMwW万]?/g) || [];
                                if (/view|观看|播放/.test(lower)) playCount = parseCount(text);
                                if (/like|赞/.test(lower) && numberParts.length > 1) likeCount = parseCount(numberParts[1]);
                                if (/comment|评论/.test(lower) && numberParts.length > 2) commentCount = parseCount(numberParts[2]);
                            }
                            const href = pickHref(root);
                            const videoId = (provisionalVideoId.startsWith('tk_dom_') && !href)
                                ? `tk_dom_${hashText(`${title}|${publishTime}|${playCount}|${likeCount}|${commentCount}`)}`
                                : provisionalVideoId;
                            if (seen.has(videoId)) return;
                            seen.add(videoId);

                            out.push({
                                video_id: videoId,
                                video_url: href,
                                title,
                                cover_url: pickImage(contentCell) || pickImage(root),
                                publish_time: publishTime,
                                duration: 0,
                                play_count: playCount,
                                like_count: likeCount,
                                comment_count: commentCount,
                                share_count: shareCount,
                                collect_count: collectCount,
                                privacy_status: privacyStatus,
                                _thumb_box: pickThumbBox(contentCell) || pickThumbBox(root),
                            });
                        };

                        const tableRows = Array.from(document.querySelectorAll('tbody tr, [role="row"]')).filter((row) => {
                            const cells = row.querySelectorAll(':scope > td, :scope > th, :scope > [role="cell"], :scope > [role="gridcell"]');
                            const text = normalize(row.innerText || row.textContent || '');
                            return cells.length >= 5 && text && !/^内容|content$/i.test(text);
                        });
                        tableRows.slice(0, 80).forEach((row, idx) => pushVideo(row, idx, true));

                        if (!out.length) {
                            const videoLinks = Array.from(document.querySelectorAll('a[href*="/video/"]'))
                                .map((a) => a.href)
                                .filter(Boolean);
                            const bodyText = document.body.innerText || document.body.textContent || '';
                            const lines = bodyText.split(/\\n|\\r/).map(normalize).filter(Boolean);
                            const isDuration = (line) => /^\\d{2}:\\d{2}$/.test(line);
                            const isPrivacy = (line) => /^(Everyone|Only me|Only you|Friends|Followers|Public|Private|所有人|公开|私密|仅自己|好友)$/i.test(line);
                            const isCount = (line) => /^[0-9][0-9,.]*(?:\\.\\d+)?\\s*[kKmMwW万]?$/.test(line);
                            let idx = 0;
                            let durationIndex = 0;
                            for (let i = 0; i < lines.length && idx < 80; i += 1) {
                                if (!isDuration(lines[i])) continue;
                                const duration = lines[i];
                                const titleParts = [];
                                let cursor = i + 1;
                                let publishTime = '';
                                while (cursor < lines.length && !isDuration(lines[cursor])) {
                                    const maybeDate = normalizeDate(lines[cursor]);
                                    if (maybeDate) {
                                        publishTime = maybeDate;
                                        cursor += 1;
                                        break;
                                    }
                                    titleParts.push(lines[cursor]);
                                    cursor += 1;
                                }
                                if (!publishTime) continue;
                                let privacyStatus = '';
                                if (cursor < lines.length && isPrivacy(lines[cursor])) {
                                    privacyStatus = lines[cursor];
                                    cursor += 1;
                                }
                                if (isPrivatePrivacy(privacyStatus)) continue;
                                const counts = [];
                                while (cursor < lines.length && counts.length < 3 && !isDuration(lines[cursor])) {
                                    if (isCount(lines[cursor])) counts.push(lines[cursor]);
                                    cursor += 1;
                                }
                                if (counts.length < 3) continue;
                                const href = videoLinks[idx] || '';
                                const idMatch = href.match(/\\/video\\/(\\d+)/);
                                const videoId = idMatch
                                    ? idMatch[1]
                                    : `tk_dom_${hashText(`${titleParts.join(' ')}|${publishTime}|${counts.join('|')}`)}`;
                                if (seen.has(videoId)) {
                                    idx += 1;
                                    continue;
                                }
                                seen.add(videoId);
                                out.push({
                                    video_id: videoId,
                                    video_url: href,
                                    title: normalize(titleParts.join(' ')).slice(0, 180),
                                    cover_url: '',
                                    publish_time: publishTime,
                                    duration: 0,
                                    play_count: parseCount(counts[0]),
                                    like_count: parseCount(counts[1]),
                                    comment_count: parseCount(counts[2]),
                                    share_count: 0,
                                    collect_count: 0,
                                    privacy_status: privacyStatus,
                                    _thumb_box: boxForDuration(duration, durationIndex),
                                });
                                idx += 1;
                                durationIndex += 1;
                            }
                        }

                        if (!out.length) {
                            const links = Array.from(document.querySelectorAll('a[href*="/video/"]'));
                            const roots = [];
                            for (const link of links) {
                                const root = link.closest('tr, [role="row"], li, article, [data-e2e], [class*="card"], [class*="Card"], [class*="item"], [class*="Item"]') || link;
                                if (!roots.includes(root)) roots.push(root);
                            }
                            if (!roots.length) {
                                const fallback = 'tr, [role="row"], li, article, [data-e2e*="video"], [class*="Video"], [class*="Post"], [class*="Content"]';
                                for (const el of Array.from(document.querySelectorAll(fallback)).slice(0, 80)) {
                                    if (!roots.includes(el)) roots.push(el);
                                }
                            }
                            roots.slice(0, 80).forEach((root, idx) => pushVideo(root, idx, false));
                        }
                        return out;
                    }"""
                )
                videos = self._merge_tiktok_videos(api_videos, dom_videos or [])

                seen_video_ids = {str(video.get("video_id") or "") for video in videos or [] if video.get("video_id")}
                seen_video_keys = {
                    (
                        str(video.get("title") or "").strip(),
                        str(video.get("publish_time") or "").strip(),
                        int(video.get("play_count") or 0),
                        int(video.get("like_count") or 0),
                        int(video.get("comment_count") or 0),
                    )
                    for video in videos or []
                }
                stale_scrolls = 0
                for _ in range(60):
                    more_videos = await page.evaluate(
                        """() => {
                            const normalize = (text) => (text || '').replace(/\\s+/g, ' ').trim();
                            const parseCount = (text) => {
                                const raw = normalize(text).toLowerCase().replace(/,/g, '');
                                const match = raw.match(/([0-9]+(?:\\.[0-9]+)?)/);
                                if (!match) return 0;
                                let value = Number(match[1]);
                                if (raw.includes('k')) value *= 1000;
                                if (raw.includes('m')) value *= 1000000;
                                if (raw.includes('w') || raw.includes('万')) value *= 10000;
                                return Math.round(value);
                            };
                            const isPrivatePrivacy = (text) => /^(Only me|Only you|Private|仅自己|私密)$/i.test(normalize(text));
                            const hashText = (text) => {
                                let hash = 0;
                                for (let i = 0; i < text.length; i += 1) {
                                    hash = ((hash << 5) - hash + text.charCodeAt(i)) | 0;
                                }
                                return Math.abs(hash).toString(36);
                            };
                            const pickImage = (root) => {
                                const img = root.querySelector('img');
                                if (img) {
                                    const src = img.currentSrc || img.src || img.getAttribute('src') || '';
                                    if (src && !src.startsWith('blob:')) return src;
                                }
                                const video = root.querySelector('video[poster]');
                                if (video && video.poster && !video.poster.startsWith('blob:')) return video.poster;
                                return '';
                            };
                            const boxForDuration = (duration, durationIndex) => {
                                const candidates = Array.from(document.querySelectorAll('*')).filter((el) => {
                                    const text = normalize(el.innerText || el.textContent || '');
                                    if (text !== duration) return false;
                                    const rect = el.getBoundingClientRect();
                                    return rect.width > 5 && rect.height > 5;
                                });
                                let el = candidates[durationIndex];
                                if (!el) return null;
                                let best = el.getBoundingClientRect();
                                for (let depth = 0; depth < 8 && el && el.parentElement; depth += 1) {
                                    const rect = el.parentElement.getBoundingClientRect();
                                    if (rect.width >= 40 && rect.width <= 160 && rect.height >= 40 && rect.height <= 160) {
                                        best = rect;
                                    }
                                    if (rect.width > 220 || rect.height > 220) break;
                                    el = el.parentElement;
                                }
                                return {
                                    x: Math.max(0, best.x),
                                    y: Math.max(0, best.y),
                                    width: Math.max(1, Math.min(best.width, window.innerWidth - best.x)),
                                    height: Math.max(1, Math.min(best.height, window.innerHeight - best.y)),
                                };
                            };
                            const rectToBox = (rect) => {
                                if (!rect || rect.width < 20 || rect.height < 20) return null;
                                return {
                                    x: Math.max(0, rect.x),
                                    y: Math.max(0, rect.y),
                                    width: Math.max(1, Math.min(rect.width, window.innerWidth - rect.x)),
                                    height: Math.max(1, Math.min(rect.height, window.innerHeight - rect.y)),
                                };
                            };
                            const pickThumbBox = (root) => {
                                const media = Array.from(root.querySelectorAll('img, video, canvas')).find((el) => {
                                    const rect = el.getBoundingClientRect();
                                    return rect.width >= 35 && rect.width <= 180 && rect.height >= 35 && rect.height <= 220;
                                });
                                if (media) return rectToBox(media.getBoundingClientRect());
                                const styled = Array.from(root.querySelectorAll('*')).find((el) => {
                                    const rect = el.getBoundingClientRect();
                                    const bg = getComputedStyle(el).backgroundImage || '';
                                    return rect.width >= 35 && rect.width <= 180 && rect.height >= 35 && rect.height <= 220 && bg.includes('url(');
                                });
                                if (styled) return rectToBox(styled.getBoundingClientRect());
                                return null;
                            };
                            const normalizeDate = (line) => {
                                const text = normalize(line);
                                const now = new Date();
                                const pad = (n) => String(n).padStart(2, '0');
                                const months = {
                                    jan: 1, feb: 2, mar: 3, apr: 4, may: 5, jun: 6,
                                    jul: 7, aug: 8, sep: 9, oct: 10, nov: 11, dec: 12,
                                };
                                let match = text.match(/(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\\s+(\\d{1,2}),\\s*(?:(\\d{4}),\\s*)?/i);
                                if (match) return `${match[3] || now.getFullYear()}-${pad(months[match[1].slice(0, 3).toLowerCase()])}-${pad(match[2])}`;
                                match = text.match(/(\\d{4})[\\/\\-年](\\d{1,2})[\\/\\-月](\\d{1,2})/);
                                if (match) return `${match[1]}-${pad(match[2])}-${pad(match[3])}`;
                                match = text.match(/(\\d{1,2})[\\/\\-](\\d{1,2})/);
                                if (match) return `${now.getFullYear()}-${pad(match[1])}-${pad(match[2])}`;
                                match = text.match(/(\\d{1,2})月(\\d{1,2})日/);
                                if (match) return `${now.getFullYear()}-${pad(match[1])}-${pad(match[2])}`;
                                return '';
                            };
                            const pickTitleAndDate = (contentCell) => {
                                const text = contentCell ? (contentCell.innerText || contentCell.textContent || '') : '';
                                const lines = text.split(/\\n|\\r/).map(normalize).filter(Boolean);
                                let title = '';
                                let publishTime = '';
                                for (const line of lines) {
                                    if (!publishTime && /\\d{1,4}[\\/\\-年]\\d{1,2}|\\d{1,2}月\\d{1,2}日|\\d{1,2}:\\d{2}/.test(line)) {
                                        publishTime = normalizeDate(line);
                                        continue;
                                    }
                                    if (!title && line.length > 1 && line.length <= 180 && !/^\\d{1,2}:\\d{2}$/.test(line)) {
                                        title = line;
                                    }
                                }
                                return { title, publishTime };
                            };
                            const rows = Array.from(document.querySelectorAll('tbody tr, [role="row"]')).filter((row) => {
                                const rect = row.getBoundingClientRect();
                                const cells = row.querySelectorAll(':scope > td, :scope > th, :scope > [role="cell"], :scope > [role="gridcell"]');
                                const text = normalize(row.innerText || row.textContent || '');
                                return rect.bottom > 0 && rect.top < window.innerHeight && cells.length >= 5 && text && !/^内容|content$/i.test(text);
                            });
                            const out = rows.slice(0, 100).map((row) => {
                                const cells = Array.from(row.querySelectorAll(':scope > td, :scope > th, :scope > [role="cell"], :scope > [role="gridcell"]'));
                                const contentCell = cells[0] || row;
                                const link = row.querySelector('a[href*="/video/"]');
                                const href = link && link.href ? link.href : '';
                                const idFromHref = (href.match(/\\/video\\/(\\d+)/) || [])[1] || '';
                                const text = normalize(row.innerText || row.textContent || '');
                                const idFromText = (text.match(/\\b(\\d{16,22})\\b/) || [])[1] || '';
                                const privacyStatus = normalize(cells[1]?.innerText || cells[1]?.textContent || '');
                                if (isPrivatePrivacy(privacyStatus)) return null;
                                const titleAndDate = pickTitleAndDate(contentCell);
                                const playCount = parseCount(cells[2]?.innerText || cells[2]?.textContent || '');
                                const likeCount = parseCount(cells[3]?.innerText || cells[3]?.textContent || '');
                                const commentCount = parseCount(cells[4]?.innerText || cells[4]?.textContent || '');
                                const videoId = idFromHref || idFromText || `tk_dom_${hashText(`${titleAndDate.title}|${titleAndDate.publishTime}|${playCount}|${likeCount}|${commentCount}`)}`;
                                return {
                                    video_id: videoId,
                                    video_url: href,
                                    title: titleAndDate.title,
                                    cover_url: pickImage(contentCell) || pickImage(row),
                                    publish_time: titleAndDate.publishTime,
                                    duration: 0,
                                    play_count: playCount,
                                    like_count: likeCount,
                                    comment_count: commentCount,
                                    share_count: 0,
                                    collect_count: 0,
                                    privacy_status: privacyStatus,
                                    _thumb_box: pickThumbBox(contentCell) || pickThumbBox(row),
                                };
                            }).filter(Boolean);
                            const bodyText = document.body.innerText || document.body.textContent || '';
                            const lines = bodyText.split(/\\n|\\r/).map(normalize).filter(Boolean);
                            const isDuration = (line) => /^\\d{2}:\\d{2}$/.test(line);
                            const isPrivacy = (line) => /^(Everyone|Only me|Only you|Friends|Followers|Public|Private|所有人|公开|私密|仅自己|好友)$/i.test(line);
                            const isCount = (line) => /^[0-9][0-9,.]*(?:\\.\\d+)?\\s*[kKmMwW万]?$/.test(line);
                            let idx = 0;
                            let durationIndex = 0;
                            for (let i = 0; i < lines.length && idx < 100; i += 1) {
                                if (!isDuration(lines[i])) continue;
                                const duration = lines[i];
                                const titleParts = [];
                                let cursor = i + 1;
                                let publishTime = '';
                                while (cursor < lines.length && !isDuration(lines[cursor])) {
                                    const maybeDate = normalizeDate(lines[cursor]);
                                    if (maybeDate) {
                                        publishTime = maybeDate;
                                        cursor += 1;
                                        break;
                                    }
                                    titleParts.push(lines[cursor]);
                                    cursor += 1;
                                }
                                if (!publishTime) continue;
                                let privacyStatus = '';
                                if (cursor < lines.length && isPrivacy(lines[cursor])) {
                                    privacyStatus = lines[cursor];
                                    cursor += 1;
                                }
                                if (isPrivatePrivacy(privacyStatus)) continue;
                                const counts = [];
                                while (cursor < lines.length && counts.length < 3 && !isDuration(lines[cursor])) {
                                    if (isCount(lines[cursor])) counts.push(lines[cursor]);
                                    cursor += 1;
                                }
                                if (counts.length < 3) continue;
                                const source = `${titleParts.join(' ')} ${publishTime} ${counts.join(' ')}`;
                                const idFromText = (source.match(/\\b(\\d{16,22})\\b/) || [])[1] || '';
                                const videoId = idFromText || `tk_dom_${hashText(`${titleParts.join(' ')}|${publishTime}|${counts.join('|')}`)}`;
                                out.push({
                                    video_id: videoId,
                                    video_url: '',
                                    title: normalize(titleParts.join(' ')).slice(0, 180),
                                    cover_url: '',
                                    publish_time: publishTime,
                                    duration: 0,
                                    play_count: parseCount(counts[0]),
                                    like_count: parseCount(counts[1]),
                                    comment_count: parseCount(counts[2]),
                                    share_count: 0,
                                    collect_count: 0,
                                    privacy_status: privacyStatus,
                                    _thumb_box: boxForDuration(duration, durationIndex),
                                });
                                idx += 1;
                                durationIndex += 1;
                            }
                            return out;
                        }"""
                    )

                    added = 0
                    for video in more_videos or []:
                        video_id = str(video.get("video_id") or "")
                        video_key = (
                            str(video.get("title") or "").strip(),
                            str(video.get("publish_time") or "").strip(),
                            int(video.get("play_count") or 0),
                            int(video.get("like_count") or 0),
                            int(video.get("comment_count") or 0),
                        )
                        if not video_id or video_id in seen_video_ids or video_key in seen_video_keys:
                            continue
                        videos.append(video)
                        seen_video_ids.add(video_id)
                        seen_video_keys.add(video_key)
                        added += 1

                    await page.mouse.move(900, 500)
                    await page.mouse.wheel(0, 250)
                    await asyncio.sleep(1)

                    if added:
                        stale_scrolls = 0
                    else:
                        stale_scrolls += 1
                    if stale_scrolls >= 20:
                        break

                if api_videos:
                    videos = self._merge_tiktok_videos(videos, api_videos)

                cover_dir = BASE_DIR / "videoFile" / "tiktok_covers"
                cover_dir.mkdir(parents=True, exist_ok=True)
                account_handle = ""
                try:
                    for account in cookie_manager.list_flat_accounts():
                        if account.get("account_id") == account_id:
                            account_handle = str(account.get("name") or account.get("username") or "").strip().lstrip("@")
                            break
                except Exception:
                    account_handle = ""
                for video in videos or []:
                    thumb_box = video.pop("_thumb_box", None)
                    video_id_for_url = str(video.get("video_id") or "").strip()
                    video_url_for_cover = str(video.get("video_url") or "").strip()
                    if (
                        account_handle
                        and re.fullmatch(r"\d{16,22}", video_id_for_url)
                        and "/video/" not in video_url_for_cover
                    ):
                        video["video_url"] = f"https://www.tiktok.com/@{account_handle}/video/{video_id_for_url}"
                    oembed_cover = await self._download_tiktok_oembed_cover(video, cover_dir, network)
                    if oembed_cover:
                        video["cover_url"] = oembed_cover
                        continue
                    video_id = str(video.get("video_id") or "")
                    if video_id.startswith("tk_dom_") and not video.get("video_url"):
                        video["cover_url"] = ""
                        continue
                    if not thumb_box:
                        continue
                    try:
                        safe_video_id = re.sub(r"[^0-9A-Za-z_-]+", "_", str(video.get("video_id") or "unknown"))
                        cover_path = cover_dir / f"{safe_video_id}.png"
                        await page.screenshot(
                            path=str(cover_path),
                            clip={
                                "x": float(thumb_box.get("x", 0)),
                                "y": float(thumb_box.get("y", 0)),
                                "width": max(1.0, float(thumb_box.get("width", 1))),
                                "height": max(1.0, float(thumb_box.get("height", 1))),
                            },
                        )
                        video["cover_url"] = f"tiktok_covers/{cover_path.name}"
                    except Exception as exc:
                        logger.debug(f"[TikTok] Failed to capture thumbnail for {video.get('video_id')}: {exc}")
            except Exception as exc:
                logger.error(f"[TikTok Collector] account={account_id} page collection failed: {exc}")
                return {
                    "success": False,
                    "error": f"TikTok页面采集失败: {exc}",
                    "network_mode": network.get("mode"),
                    "proxy_ip_id": network.get("ip_id") or "",
                    "outbound_ip": outbound_ip,
                }
            finally:
                try:
                    await context.storage_state(path=str(cookie_path))
                except Exception:
                    pass
                await context.close()
                await browser.close()

        result = await self._save_tiktok_collected_videos(account_id, videos)
        result.update(
            network_mode=network.get("mode"),
            proxy_ip_id=network.get("ip_id") or "",
            outbound_ip=outbound_ip,
        )
        return result


    async def collect_all_accounts(
        self,
        account_ids: Optional[List[str]] = None,
        platform_filter: Optional[str] = None,
        instagram_backfill: bool = False,
    ) -> Dict[str, Any]:
        """Collect videos for all valid accounts, optionally filtered."""
        from myUtils.cookie_manager import cookie_manager

        allowed_ids = set(account_ids) if account_ids else None
        platform_name = platform_filter.lower() if platform_filter else None

        accounts = cookie_manager.list_flat_accounts()
        results: Dict[str, Any] = {"total": 0, "success": 0, "failed": 0, "details": []}
        orphan_deleted = self._cleanup_orphan_account_video_data(platform_name)
        if orphan_deleted:
            results["deleted_orphan"] = orphan_deleted

        tikhub_client = get_tikhub_client()

        @asynccontextmanager
        async def _maybe_tikhub(client: Optional[TikHubClient]):
            if not client:
                yield None
                return
            async with client as opened:
                yield opened

        async with _maybe_tikhub(tikhub_client) as tikhub:
            for account in accounts:
                if account.get("status") != "valid" or not account.get("cookie_file"):
                    continue
                if allowed_ids and account.get("account_id") not in allowed_ids:
                    continue
                if platform_name and account.get("platform") != platform_name:
                    continue

                platform = account["platform"]
                account_id = account["account_id"]
                cookie_file = account["cookie_file"]

                print("\n" + "=" * 50)
                print(f"[Collector] Collect account: {account['name']} ({platform})")
                print("=" * 50)

                result: Optional[Dict[str, Any]] = None
                if platform == "kuaishou":
                    if tikhub:
                        result = await self.collect_kuaishou_data_tikhub(account, tikhub, TIKHUB_MAX_PAGES)
                        if result.get("success"):
                            pass
                        else:
                            logger.warning(f"[Kuaishou] TikHub failed, falling back: {result.get('error')}")
                            result = await self.collect_kuaishou_data(cookie_file, account_id)
                    else:
                        result = await self.collect_kuaishou_data(cookie_file, account_id)
                elif platform == "xiaohongshu":
                    if tikhub:
                        result = await self.collect_xiaohongshu_data_tikhub(account, tikhub, TIKHUB_MAX_PAGES)
                        if result.get("success"):
                            pass
                        else:
                            logger.warning(f"[XHS] TikHub failed, falling back: {result.get('error')}")
                            result = await self.collect_xiaohongshu_data(cookie_file, account_id)
                    else:
                        result = await self.collect_xiaohongshu_data(cookie_file, account_id)
                elif platform == "douyin":
                    result = await self.collect_douyin_data(cookie_file, account_id)
                elif platform == "channels":
                    if tikhub:
                        result = await self.collect_channels_data_tikhub(account, tikhub, TIKHUB_MAX_PAGES)
                        if result.get("success"):
                            pass
                        else:
                            logger.warning(f"[Channels] TikHub failed, falling back: {result.get('error')}")
                            result = await self.collect_channels_data(cookie_file, account_id)
                    else:
                        result = await self.collect_channels_data(cookie_file, account_id)
                elif platform == "tiktok":
                    result = await self.collect_tiktok_data(cookie_file, account_id)
                elif platform == "instagram":
                    from platforms.instagram.analytics import read_instagram_analytics

                    try:
                        checkpoint = read_instagram_history_progress(DB_PATH, account_id) if instagram_backfill else None
                        progress = json.loads(checkpoint) if checkpoint is not None else None
                        videos, complete = await read_instagram_analytics(account, backfill_progress=progress)
                        for video in videos:
                            data = {
                                **dict.fromkeys(("play_count", "like_count", "comment_count", "collect_count", "share_count")),
                                **video,
                                "account_id": account_id,
                                "title": video.get("title") or "Instagram 作品",
                            }
                            upsert_video_analytics_by_key(
                                DB_PATH, platform="instagram", video_id=video["video_id"], data=data,
                                snapshot_day=now_beijing_naive().date().isoformat(),
                            )
                        if progress is not None:
                            save_instagram_history_progress(DB_PATH, account_id, checkpoint, progress)
                        result = {"success": True, "count": len(videos), "partial": not complete}
                        if instagram_backfill:
                            result["history_complete"] = complete
                        if not complete:
                            result["message"] = "Instagram 仅返回了部分作品，已同步可读取的数据"
                    except Exception as exc:
                        logger.warning(f"[Instagram Collector] {type(exc).__name__}")
                        error = str(exc) if isinstance(exc, ValueError) else "Instagram 主页连接或读取失败，请检查账号网络后刷新"
                        result = {"success": False, "error": error}

                if result:
                    results["total"] += 1
                    if result.get("success"):
                        results["success"] += 1
                    else:
                        results["failed"] += 1

                    results["details"].append(
                        {
                            "account": account["name"],
                            "account_id": account_id,
                            "platform": platform,
                            **result,
                        }
                    )

        return results


collector = VideoDataCollector()


if __name__ == "__main__":
    print("=" * 50)
    print("Video data auto-collector")
    print("=" * 50)

    results = asyncio.run(collector.collect_all_accounts())

    print("\n" + "=" * 50)
    print("Collection report")
    print("=" * 50)
    print(f"Total accounts: {results['total']}")
    print(f"Success: {results['success']}")
    print(f"Failed: {results['failed']}")

    for detail in results["details"]:
        status = "OK" if detail.get("success") else "FAIL"
        count = detail.get("count", 0)
        error = detail.get("error", "")
        if detail.get("success"):
            print(f"{status} {detail['account']} ({detail['platform']}): {count} videos")
        else:
            print(f"{status} {detail['account']} ({detail['platform']}): {error}")
