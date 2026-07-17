"""
TikTok 上传模块 - 平台层统一入口

说明：
- 复用仓库已有 `uploader/tk_uploader/main_chrome.py` 的 Playwright 上传逻辑。
- 只在这里做平台码、路径解析、发布时间解析和统一返回结构。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from ..base import BasePlatform
from ..path_utils import resolve_cookie_file, resolve_video_file


class TikTokUpload(BasePlatform):
    def __init__(self):
        super().__init__(platform_code=6, platform_name="TikTok")

    async def login(self, account_id: str, **kwargs) -> Dict[str, Any]:
        raise NotImplementedError("请使用 FastAPI auth V2 登录服务")

    def _parse_publish_date(self, publish_date: Optional[Any]) -> Any:
        if not publish_date:
            return 0
        if isinstance(publish_date, datetime):
            return publish_date
        if isinstance(publish_date, (int, float)):
            return datetime.fromtimestamp(publish_date)
        if isinstance(publish_date, str):
            s = publish_date.strip().replace("T", " ").replace("Z", "")
            try:
                return datetime.fromisoformat(s)
            except Exception:
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                    try:
                        return datetime.strptime(s, fmt)
                    except Exception:
                        continue
        return publish_date

    async def upload(
        self,
        account_file: str,
        title: str,
        file_path: str,
        tags: list,
        publish_date: Optional[Any] = None,
        thumbnail_path: Optional[str] = None,
        description: str = "",
        **kwargs,
    ) -> Dict[str, Any]:
        from uploader.tk_uploader.main_chrome import TiktokVideo

        account_file = resolve_cookie_file(account_file)
        file_path = resolve_video_file(file_path)
        publish_value = self._parse_publish_date(publish_date)

        upload_title = str(title or "").splitlines()[0].strip()
        if description:
            upload_title = f"{upload_title}\n{description.strip()}" if upload_title else description.strip()

        uploader = TiktokVideo(
            upload_title,
            file_path,
            tags or [],
            publish_value,
            account_file,
            thumbnail_path=thumbnail_path,
        )
        result = await uploader.main()
        if isinstance(result, dict) and result:
            return {
                "success": True,
                "message": result.get("message") or "TikTok 上传成功",
                "video_id": result.get("video_id") or "",
                "video_url": result.get("video_url") or "",
                "data": {
                    "title": result.get("title") or upload_title,
                    "thumbnail": result.get("thumbnail") or thumbnail_path or "",
                    "file_path": result.get("file_path") or file_path,
                },
            }

        return {
            "success": True,
            "message": "TikTok 上传成功",
            "video_url": None,
            "data": {
                "title": upload_title,
                "file_path": file_path,
            },
        }


tiktok_upload = TikTokUpload()
