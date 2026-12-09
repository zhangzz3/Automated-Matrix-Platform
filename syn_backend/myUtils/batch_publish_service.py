"""
批量发布服务
功能：
1. 支持多账号、多平台批量发布
2. 智能任务分配
3. 失败自动重试
4. 进度实时反馈
5. 验证码自动处理（后移队列）
"""
import uuid
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Optional
import json

from myUtils.exceptions import CaptchaRequiredException, AccountBlockedException
from myUtils.cancellation import publish_submitted, publish_task_id, raise_if_cancelled
from myUtils.cookie_manager import cookie_manager
from loguru import logger
from platforms.registry import get_uploader_by_platform_code
from platforms.path_utils import resolve_cookie_file, resolve_video_file
from fastapi_app.core.timezone_utils import now_beijing_iso

class BatchPublishService:
    """批量发布服务（已迁移到 Celery）"""

    def __init__(self, task_manager=None):
        """
        初始化批量发布服务

        Args:
            task_manager: (已弃用) 保留用于向后兼容，实际不再使用
        """
        # task_manager 参数保留用于向后兼容，但不再使用
        if task_manager is not None:
            logger.warning("[BatchPublish] task_manager 参数已弃用，任务已迁移到 Celery")
        self.task_manager = task_manager

    def _resolve_account_network(self, account_id: str) -> Dict[str, object]:
        """Resolve publishing network without allowing a bound proxy to fall back to local traffic."""
        from myUtils.account_network import resolve_account_network

        network = resolve_account_network(str(account_id))
        logger.info(
            f"[Publish Proxy] account={account_id} mode={network.get('mode')} "
            f"proxy={(network.get('proxy') or {}).get('server') or '-'}"
        )
        return network

    def _resolve_account_proxy(self, account_id: str) -> Optional[Dict[str, str]]:
        """Backward-compatible proxy accessor backed by the strict network resolver."""
        return self._resolve_account_network(account_id).get("proxy")

    async def handle_single_publish(self, data: Dict, *, task_id=None) -> Dict:
        """处理单个发布任务"""
        platform = data.get('platform')
        account_id = data.get('account_id')
        cookie_file = data.get('cookie_file')

        # 回退逻辑：如果 account_id 或 cookie_file 为空，尝试从数组获取
        if not account_id and data.get('accounts'):
            account_id = data['accounts'][0]
            logger.warning(f"[Publish] account_id为空，使用accounts[0]: {account_id}")

        if not cookie_file and data.get('account_files'):
            cookie_file = data['account_files'][0]
            logger.warning(f"[Publish] cookie_file为空，使用account_files[0]: {cookie_file}")

        # 兼容两种字段名：video_path 和 file_path
        video_path = data.get('video_path') or data.get('file_path')
        title = data.get('title', '')
        description = data.get('description', '')  # 提取 description
        tags = data.get('tags') or data.get('topics') or []
        publish_date = data.get('publish_date', 0)
        thumbnail_path = data.get('thumbnail_path', '')
        content_type = data.get('content_type', 'video')
        image_paths = data.get('image_paths') or []

        logger.info(f"[Publish] 开始发布: {account_id} @ platform_{platform}")
        logger.info(f"   标题: {title}")
        logger.info(f"   描述: {description}")
        logger.info(f"   标签: {tags}")
        logger.info(f"   视频: {video_path}")

        # 检查点①：任务刚开始，用户已取消则直接停止（浏览器都不会打开）
        raise_if_cancelled(task_id, stage="发布任务启动前")

        # 检查必需字段是否为 None
        if content_type == "image":
            if not image_paths:
                error_msg = f"图片路径为空: file_id={data.get('file_id')}, account_id={account_id}"
                logger.error(f"[Publish] {error_msg}")
                raise ValueError(error_msg)
        elif not video_path:
            error_msg = f"视频路径为空: file_id={data.get('file_id')}, account_id={account_id}"
            logger.error(f"[Publish] {error_msg}")
            raise ValueError(error_msg)

        if not cookie_file:
            error_msg = f"Cookie文件路径为空: file_id={data.get('file_id')}, account_id={account_id}"
            logger.error(f"[Publish] {error_msg}")
            logger.error(f"[Publish] 任务数据: {json.dumps(data, ensure_ascii=False)}")
            raise ValueError(error_msg)

        if not account_id:
            error_msg = f"账号ID为空: file_id={data.get('file_id')}, cookie_file={cookie_file}"
            logger.error(f"[Publish] {error_msg}")
            logger.error(f"[Publish] 任务数据: {json.dumps(data, ensure_ascii=False)}")
            raise ValueError(error_msg)

        try:
            if not isinstance(platform, int):
                platform = int(platform)

            uploader = get_uploader_by_platform_code(platform)

            # 抖音：避免把 hashtags 混进标题
            upload_title = str(title or "").splitlines()[0].strip()
            if platform == 3 and "#" in upload_title:
                upload_title = upload_title.split("#", 1)[0].strip()

            # 兼容旧数据：cookie_file/video_path 可能只有文件名（相对路径）
            cookie_file = resolve_cookie_file(cookie_file)
            account_info = cookie_manager.get_account_by_id(account_id) or {}
            account_name = (
                data.get("account_name")
                or data.get("accountName")
                or account_info.get("name")
                or account_id
            )
            network = self._resolve_account_network(account_id)
            proxy = network.get("proxy")

            # 图文/多图发布：解析图片路径；视频发布：解析视频路径
            upload_kwargs = {
                "account_file": cookie_file,
                "title": upload_title,
                "tags": tags or [],
                "publish_date": publish_date if publish_date != 0 else None,
                "thumbnail_path": thumbnail_path or None,
                "product_link": data.get("product_link", "") or data.get("productLink", ""),
                "product_title": data.get("product_title", "") or data.get("productTitle", ""),
                "category": data.get("category"),
                "category_id": data.get("category_id", 160),
                "description": description or "",
                "account_id": account_id,
                "account_name": account_name,
                "user_id": account_info.get("user_id") or "",
                "proxy": proxy,
                "disable_proxy": bool(network.get("disable_proxy", True)),
            }
            selected_music = data.get("music")
            if isinstance(selected_music, dict) and (selected_music.get("music_id") or selected_music.get("music_name")):
                upload_kwargs["music"] = {
                    "music_id": str(selected_music.get("music_id") or ""),
                    "music_name": str(selected_music.get("music_name") or ""),
                    "music_author": str(selected_music.get("music_author") or ""),
                    "duration": int(selected_music.get("duration") or 0),
                    "source": str(selected_music.get("source") or ""),
                    "category_id": str(selected_music.get("category_id") or ""),
                }

            if content_type == "image":
                resolved_image_paths = [resolve_video_file(p) for p in image_paths if p]
                missing = [p for p in resolved_image_paths if not Path(str(p)).exists()]
                if missing:
                    raise FileNotFoundError(f"图片文件不存在: {missing}")
                # file_path 保持兼容性：用第一张图片占位
                upload_kwargs["file_path"] = resolved_image_paths[0]
                upload_kwargs["content_type"] = "image"
                upload_kwargs["image_paths"] = resolved_image_paths
            else:
                video_path = resolve_video_file(video_path)
                try:
                    if not Path(str(video_path)).exists():
                        raise FileNotFoundError(f"视频文件不存在: {video_path}")
                except Exception as e:
                    raise FileNotFoundError(f"视频文件不存在: {video_path}") from e
                upload_kwargs["file_path"] = video_path

            # 始终透传 task_id：上传器需要在点击发布前检查取消标记
            if task_id:
                upload_kwargs.update(task_id=task_id, task_data=data, account=account_info)
            elif platform == 7:
                upload_kwargs.update(task_data=data, account=account_info)

            # 检查点②：即将启动浏览器，用户已取消则不再打开
            raise_if_cancelled(task_id, stage="启动浏览器上传前")

            cancellation_context = publish_task_id.set(task_id)
            submission_context = publish_submitted.set(False)
            try:
                result = await uploader.upload(**upload_kwargs)
            finally:
                publish_submitted.reset(submission_context)
                publish_task_id.reset(cancellation_context)

            # 检查结果中是否包含验证码标识
            if result is None:
                raise RuntimeError("平台上传器未返回发布结果，无法确认是否发布成功")
            if not isinstance(result, dict):
                raise RuntimeError(f"平台上传器返回了不支持的结果类型: {type(result).__name__}")

            if result.get('captcha_required'):
                logger.warning(f"[Publish] 检测到验证码: {account_id} @ platform_{platform}")
                # 标记账号状态为需要验证
                cookie_manager.update_account(account_id, status='needs_verification')
                error = CaptchaRequiredException(
                    message=result.get('error', '需要人工处理验证码'),
                    account_id=account_id,
                    platform=platform
                )
                if result.get("diagnostic"):
                    error.diagnostic = result["diagnostic"]
                raise error

            # 检查账号是否被封禁
            if result.get('account_blocked'):
                logger.error(f"[Publish] 账号被封禁: {account_id} @ platform_{platform}")
                cookie_manager.update_account(account_id, status='blocked')
                raise AccountBlockedException(
                    account_id=account_id,
                    platform=platform
                )

            if platform == 7 and result.get("status") == "pending_confirmation":
                return result
            if result.get('success') is True:
                logger.info(f"[Publish] 发布成功: {account_id} @ platform_{platform}")
                # 更新账号状态为正常
                cookie_manager.update_account(account_id, status='valid')
                evidence = result.get("evidence") or (result.get("data") or {}).get("evidence")
                return {
                    "success": True,
                    "account_id": account_id,
                    "platform": platform,
                    "video_url": result.get('video_url'),
                    "video_id": result.get("video_id") or (result.get("data") or {}).get("video_id") or "",
                    "title": result.get("title") or (result.get("data") or {}).get("title") or upload_title,
                    "thumbnail": result.get("thumbnail") or (result.get("data") or {}).get("thumbnail") or thumbnail_path or "",
                    "published_at": now_beijing_iso(),
                    "evidence": evidence,
                    "platform_result": result,
                }
            else:
                error = (
                    result.get('error')
                    or result.get('message')
                    or result.get('detail')
                    or json.dumps(result, ensure_ascii=False)
                )
                raise Exception(error)

        except CaptchaRequiredException:
            # 验证码异常，需要特殊处理（任务队列会自动后移）
            raise
        except AccountBlockedException:
            # 账号封禁异常，直接失败不重试
            raise
        except Exception as e:
            logger.error(f"[Publish] 发布失败: {account_id} @ platform_{platform}")
            logger.error(f"   错误: {str(e)}")
            raise

    async def handle_batch_publish(self, data: Dict) -> Dict:
        """
        处理批量发布任务（主任务，会拆分为多个子任务）
        注意：此方法现已由 Celery 任务调用，不再通过内存队列
        """
        batch_id = data.get('batch_id', str(uuid.uuid4()))
        items = data.get('items', [])

        logger.info(f"📦 [BatchPublish] 开始批量发布: {batch_id}, 任务数: {len(items)}")

        # 使用 Celery 提交子任务
        from fastapi_app.tasks.publish_tasks import publish_single_task
        from fastapi_app.tasks.task_state_manager import task_state_manager

        sub_task_ids = []
        for item in items:
            # 使用 Celery 提交任务
            result = publish_single_task.apply_async(
                kwargs={'task_data': item},
                priority=item.get('priority', 5)
            )
            sub_task_ids.append(result.id)

            # 保存子任务到状态管理器
            task_state_manager.create_task(
                task_id=result.id,
                task_type="publish",
                data=item,
                priority=item.get('priority', 5),
                parent_task_id=batch_id
            )

        logger.info(f"✅ [BatchPublish] 批量任务已提交: {batch_id}, 子任务数: {len(sub_task_ids)}")

        return {
            "success": True,
            "batch_id": batch_id,
            "task_ids": sub_task_ids,
            "total_tasks": len(sub_task_ids)
        }

    def create_batch_publish_task(
        self,
        material_id: int,
        accounts: List[Dict],
        title: str,
        tags: List[str],
        publish_date: int = 0,
        description: str = '',
        thumbnail_path: Optional[str] = None,
        priority: int = 5
    ) -> str:
        """创建批量发布任务（使用 Celery）"""

        # 生成批次ID
        batch_id = f"batch_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"

        # 准备发布项
        items = []
        for account in accounts:
            item = {
                'account_id': account['account_id'],
                'platform': account['platform'],
                'cookie_file': account['cookie_file'],
                'video_path': account.get('video_path'),  # 从请求中获取
                'title': title,
                'tags': tags,
                'publish_date': publish_date,
                'description': description,
                'thumbnail_path': thumbnail_path,
                # 平台特定参数
                'productLink': account.get('productLink', ''),
                'productTitle': account.get('productTitle', ''),
                'category': account.get('category'),
                'category_id': account.get('category_id')
            }
            items.append(item)

        # 使用 Celery 提交批量任务
        from fastapi_app.tasks.publish_tasks import publish_batch_task
        from fastapi_app.tasks.task_state_manager import task_state_manager

        batch_data = {
            'batch_id': batch_id,
            'material_id': material_id,
            'items': items,
            'priority': priority
        }

        # 提交到 Celery
        result = publish_batch_task.apply_async(
            kwargs={'batch_data': batch_data},
            priority=priority
        )

        # 保存批次任务状态
        task_state_manager.create_task(
            task_id=result.id,
            task_type="batch_publish",
            data=batch_data,
            priority=priority
        )

        logger.info(f"✅ [BatchPublish] 批量发布任务已创建: {batch_id}, 包含 {len(items)} 个发布任务")

        return batch_id

    def get_batch_status(self, batch_id: str) -> Dict:
        """获取批量任务状态（从 Redis 查询）"""
        from fastapi_app.tasks.task_state_manager import task_state_manager

        # 查询批次主任务
        batch_status = task_state_manager.get_task_state(batch_id)
        if not batch_status:
            return {"error": "批次不存在"}

        # 查询所有子任务
        sub_tasks = []
        task_ids = batch_status.get('result', {}).get('task_ids', [])

        for task_id in task_ids:
            task_status = task_state_manager.get_task_state(task_id)
            if task_status:
                sub_tasks.append(task_status)

        # 统计状态
        stats = {
            "total": len(sub_tasks),
            "success": sum(1 for t in sub_tasks if t['status'] == 'success'),
            "failed": sum(1 for t in sub_tasks if t['status'] == 'failed'),
            "running": sum(1 for t in sub_tasks if t['status'] == 'running'),
            "pending": sum(1 for t in sub_tasks if t['status'] in ['pending', 'retry'])
        }

        return {
            "batch_id": batch_id,
            "batch_status": batch_status['status'],
            "stats": stats,
            "tasks": sub_tasks,
            "created_at": batch_status.get('created_at'),
            "started_at": batch_status.get('started_at'),
            "completed_at": batch_status.get('completed_at')
        }

# 全局实例
_batch_publish_service_instance = None

def get_batch_publish_service(task_manager=None) -> BatchPublishService:
    """
    获取批量发布服务实例

    Args:
        task_manager: (已弃用) 保留用于向后兼容
    """
    global _batch_publish_service_instance
    if _batch_publish_service_instance is None:
        _batch_publish_service_instance = BatchPublishService(task_manager)
    return _batch_publish_service_instance
