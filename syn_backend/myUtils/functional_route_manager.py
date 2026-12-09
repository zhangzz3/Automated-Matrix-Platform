import sqlite3
import json
from pathlib import Path
from typing import List, Dict, Any, Optional
from loguru import logger
import os

try:
    from fastapi_app.core.config import settings

    DB_PATH = Path(settings.DATABASE_PATH)
except Exception:
    BASE_DIR = Path(__file__).parent.parent
    DB_PATH = BASE_DIR / os.getenv("DB_PATH_REL", "db/database.db")


DEFAULT_ROUTES = [
    (
        "douyin",
        "close_guide",
        "DY_GUIDE_CLOSE",
        "",
        json.dumps({"close_btn": 'button:has-text("我知道了")', "shepherd": ".shepherd-button"}),
        "",
    ),
    (
        "kuaishou",
        "close_guide",
        "KS_GUIDE_CLOSE",
        "",
        json.dumps({"popover_close": ".guide-popover .close", "mask_close": ".ant-modal-close"}),
        "",
    ),
    (
        "douyin",
        "scraper",
        "DY_VIDEO_LIST",
        "https://creator.douyin.com/creator-micro/content/manage",
        "",
        """() => {
            const videoCards = document.querySelectorAll('div[class*="video-card-"]');
            return Array.from(videoCards).map(card => {
                const text = card.innerText;
                const getStat = (label) => {
                    const regex = new RegExp(label + '\\s*([\\d\\w.]+)');
                    const match = text.match(regex);
                    return match ? match[1] : "0";
                };
                return {
                    title: card.querySelector('div[class*="info-title-text-"]')?.innerText.trim(),
                    play_count: getStat("播放"),
                    like_count: getStat("点赞"),
                    comment_count: getStat("评论"),
                    share_count: getStat("分享"),
                    publish_time: text.match(/\\d{4}年\\d{2}月\\d{2}日\\s*\\d{2}:\\d{2}/)?.[0]
                };
            });
         }""",
    ),
    (
        "kuaishou",
        "scraper",
        "KS_VIDEO_LIST",
        "https://cp.kuaishou.com/article/manage/video",
        "",
        """() => {
            const items = document.querySelectorAll(".video-item");
            return Array.from(items).map(item => {
                const title = item.querySelector(".video-item__detail__row__title")?.innerText;
                const stats = Array.from(item.querySelectorAll(".video-item__detail__row__label")).map(l => l.innerText);
                return {
                    title: title,
                    play_count: stats[0] || "0",
                    like_count: stats[1] || "0",
                    comment_count: stats[2] || "0",
                    publish_time: item.querySelector(".video-item__detail__row__time")?.innerText
                };
            });
         }""",
    ),
]

class FunctionalRouteManager:
    """管理和执行平台功能路由（抓取、关闭引导等）"""

    def __init__(self, db_path: str = str(DB_PATH)):
        self.db_path = db_path
        self._ensure_schema()

    def _connect(self):
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(self.db_path)

    def _ensure_schema(self) -> None:
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS functional_routes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        platform TEXT NOT NULL,
                        route_type TEXT NOT NULL,
                        route_name TEXT NOT NULL,
                        url_pattern TEXT DEFAULT '',
                        selectors TEXT DEFAULT '',
                        js_logic TEXT DEFAULT '',
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(platform, route_type, route_name)
                    )
                    """
                )
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO functional_routes
                    (platform, route_type, route_name, url_pattern, selectors, js_logic)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    DEFAULT_ROUTES,
                )
                conn.commit()
        except Exception as e:
            logger.error(f"Failed to ensure functional routes schema: {e}")

    def get_routes(self, platform: str, route_type: str) -> List[Dict[str, Any]]:
        """获取特定平台和类型的路由"""
        try:
            self._ensure_schema()
            with self._connect() as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute(
                    "SELECT * FROM functional_routes WHERE platform = ? AND route_type = ?",
                    (platform, route_type)
                )
                return [dict(row) for row in cursor.fetchall()]
        except Exception as e:
            logger.error(f"Failed to get routes: {e}")
            return []

    async def execute_close_guides(self, page, platform: str):
        """执行指定平台的关闭引导路由"""
        routes = self.get_routes(platform, "close_guide")
        for route in routes:
            try:
                logger.info(f"Executing close_guide route: {route['route_name']}")
                selectors = json.loads(route['selectors']) if route['selectors'] else {}
                
                # 如果有 JS 逻辑优先执行
                if route['js_logic']:
                    await page.evaluate(route['js_logic'])
                
                # 如果有选择器逻辑，依次尝试点击关闭
                for key, sel in selectors.items():
                    if "close" in key.lower() or "button" in key.lower():
                        if await page.query_selector(sel):
                            await page.click(sel)
                            logger.info(f"Clicked guide close button: {sel}")
                            await page.wait_for_timeout(500)
            except Exception as e:
                logger.warning(f"Failed to execute close_guide {route['route_name']}: {e}")

    async def run_scraper(self, page, platform: str, route_name: str) -> List[Dict[str, Any]]:
        """执行抓取路由"""
        routes = self.get_routes(platform, "scraper")
        route = next((r for r in routes if r['route_name'] == route_name), None)
        if not route:
            logger.warning(f"Scraper route {route_name} not found for {platform}")
            return []

        try:
            if route['js_logic']:
                return await page.evaluate(route['js_logic'])
            else:
                # 默认提取逻辑（基于选择器）
                # 这里可以扩展通用提取引擎
                return []
        except Exception as e:
            logger.error(f"Failed to run scraper {route_name}: {e}")
            return []

functional_route_manager = FunctionalRouteManager()
