"""
TikTok 上传模块 - 平台层统一入口

说明：
- 复用仓库已有 `uploader/tk_uploader/main_chrome.py` 的 Playwright 上传逻辑。
- 只在这里做平台码、路径解析、发布时间解析和统一返回结构。
"""

from __future__ import annotations

from datetime import datetime
import re
from typing import Any, Dict, Optional

from ..base import BasePlatform
from pathlib import Path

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

    @staticmethod
    def _normalize_tags(tags: Optional[list]) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for raw_tag in tags or []:
            tag = str(raw_tag or "").strip().lstrip("#").strip()
            if not tag or tag.casefold() in seen:
                continue
            seen.add(tag.casefold())
            result.append(tag)
        return result

    @staticmethod
    def _clean_description(title: str, description: str, tags: list[str]) -> str:
        value = str(description or "").strip()
        title_value = str(title or "").strip()

        # Older task data may already contain the title and hashtags in description.
        while title_value and value.startswith(title_value):
            value = value[len(title_value):].lstrip(" \t\r\n")

        for tag in tags:
            value = re.sub(
                rf"(?<!\S)#{re.escape(tag)}(?=\s|$)",
                "",
                value,
                flags=re.IGNORECASE,
            )
        return re.sub(r"[ \t]+", " ", value).strip()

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
        content_type = str(kwargs.get("content_type") or "video").strip().lower()
        image_paths = [resolve_video_file(path) for path in (kwargs.get("image_paths") or []) if str(path or "").strip()]
        if content_type == "image":
            if not image_paths:
                image_paths = [resolve_video_file(file_path)]
            missing = [path for path in image_paths if not Path(str(path)).is_file()]
            if missing:
                raise FileNotFoundError(f"TikTok 图文图片文件不存在: {missing}")
            if len(image_paths) > 35:
                raise ValueError("TikTok 图文最多支持 35 张图片")
            file_path = image_paths[0]
        else:
            file_path = resolve_video_file(file_path)
        publish_value = self._parse_publish_date(publish_date)

        title_value = str(title or "").splitlines()[0].strip()
        normalized_tags = self._normalize_tags(tags)
        clean_description = self._clean_description(title_value, description, normalized_tags)
        upload_title = title_value
        if content_type != "image" and clean_description:
            upload_title = f"{upload_title}\n{clean_description}" if upload_title else clean_description

        uploader = TiktokVideo(
            upload_title,
            file_path,
            normalized_tags,
            publish_value,
            account_file,
            thumbnail_path=thumbnail_path,
            proxy=kwargs.get("proxy"),
            disable_proxy=bool(kwargs.get("disable_proxy", not kwargs.get("proxy"))),
            account_id=kwargs.get("account_id"),
            user_id=kwargs.get("user_id"),
            content_type=content_type,
            image_paths=image_paths,
            music=kwargs.get("music"),
            description=clean_description if content_type == "image" else "",
        )
        result = await uploader.main()
        if not isinstance(result, dict) or result.get("success") is not True:
            raise RuntimeError("TikTok 上传器未返回明确的成功结果")

        return {
            "success": True,
            "message": result.get("message") or "TikTok 上传成功",
            "video_id": result.get("video_id") or "",
            "video_url": result.get("video_url") or "",
            "fingerprint_status": result.get("fingerprint_status") or "unknown",
            "data": {
                "title": result.get("title") or upload_title,
                "thumbnail": result.get("thumbnail") or thumbnail_path or "",
                "file_path": result.get("file_path") or file_path,
                "content_type": content_type,
                "music": result.get("music") or kwargs.get("music") or None,
                "fingerprint_status": result.get("fingerprint_status") or "unknown",
            },
        }


tiktok_upload = TikTokUpload()
