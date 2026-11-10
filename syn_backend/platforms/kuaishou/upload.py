"""
快手上传模块 - 平台层统一入口

说明：
- 当前复用旧实现 `uploader/ks_uploader/main.py`
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from ..base import BasePlatform
from ..path_utils import resolve_cookie_file, resolve_video_file


class KuaishouUpload(BasePlatform):
    def __init__(self):
        super().__init__(platform_code=4, platform_name="快手")

    async def login(self, account_id: str, **kwargs) -> Dict[str, Any]:
        raise NotImplementedError("请使用 FastAPI auth V2 登录服务")

    async def upload(
        self,
        account_file: str,
        title: str,
        file_path: str,
        tags: list,
        publish_date: Optional[Any] = None,
        description: str = "",
        **kwargs,
    ) -> Dict[str, Any]:
        from uploader.ks_uploader.main import KSVideo

        account_file = resolve_cookie_file(account_file)
        content_type = kwargs.get("content_type") or "video"
        image_paths = kwargs.get("image_paths") or []
        if content_type == "image":
            image_paths = [
                resolve_video_file(path) for path in image_paths if path
            ]
            if not image_paths:
                raise ValueError("快手图文发布缺少图片素材")
            missing = [path for path in image_paths if not Path(path).exists()]
            if missing:
                raise FileNotFoundError(f"快手图文图片文件不存在: {missing}")
            file_path = image_paths[0]
        else:
            file_path = resolve_video_file(file_path)

        publish_value: Any = 0
        if publish_date:
            if isinstance(publish_date, datetime):
                publish_value = publish_date
            elif isinstance(publish_date, (int, float)):
                publish_value = datetime.fromtimestamp(publish_date)
            elif isinstance(publish_date, str):
                s = publish_date.strip().replace("T", " ").replace("Z", "")
                try:
                    publish_value = datetime.fromisoformat(s)
                except Exception:
                    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                        try:
                            publish_value = datetime.strptime(s, fmt)
                            break
                        except Exception:
                            continue
            else:
                publish_value = publish_date

            # 快手定时发布规则验证：1小时后~14天内
            if publish_value and isinstance(publish_value, datetime):
                now = datetime.now()
                time_diff = (publish_value - now).total_seconds()
                min_delay = 1 * 3600  # 1小时
                max_delay = 14 * 24 * 3600  # 14天

                if time_diff < min_delay:
                    raise ValueError(
                        f"快手定时发布时间必须在1小时后，当前距离: {int(time_diff / 60)}分钟"
                    )
                if time_diff > max_delay:
                    raise ValueError(
                        f"快手定时发布时间不能超过14天，当前距离: {int(time_diff / 86400)}天"
                    )

        uploader = KSVideo(
            title,
            file_path,
            tags or [],
            publish_value,
            account_file,
            content_type=content_type,
            image_paths=image_paths,
            description=description or "",
            music=kwargs.get("music"),
            proxy=kwargs.get("proxy"),
            disable_proxy=bool(
                kwargs.get("disable_proxy", not kwargs.get("proxy"))
            ),
        )
        await uploader.main()

        return {"success": True, "message": "上传成功"}


kuaishou_upload = KuaishouUpload()
