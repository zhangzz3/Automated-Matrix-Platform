"""
Celery 发布任务定义
替代原有的内存队列系统，使用 Redis 持久化
"""
from __future__ import annotations

import asyncio
import json
import traceback
import sys
import os
from datetime import datetime
from typing import Dict, Any
from pathlib import Path

from celery import Task
from loguru import logger

from fastapi_app.tasks.celery_app import celery_app
from fastapi_app.tasks.task_state_manager import task_state_manager
from fastapi_app.tasks.concurrency_controller import concurrency_controller, ConcurrencyLimitException
from fastapi_app.core.timezone_utils import now_beijing_naive, now_beijing_iso
from fastapi_app.core.config import settings
from myUtils.analytics_db import upsert_video_analytics_by_key
from myUtils.cancellation import TaskCancelled, raise_if_cancelled

BASE_DIR = Path(__file__).resolve().parents[2]
ANALYTICS_DB_PATH = Path(settings.DATABASE_PATH)


def _ensure_backend_on_path() -> None:
    candidates = [
        BASE_DIR,
        BASE_DIR.parent,
        Path.cwd().resolve(),
    ]
    for candidate in candidates:
        if (candidate / "myUtils").exists():
            candidate_str = str(candidate)
            if candidate_str not in sys.path:
                sys.path.insert(0, candidate_str)
            pythonpath = os.environ.get("PYTHONPATH", "")
            if candidate_str not in pythonpath.split(os.pathsep):
                os.environ["PYTHONPATH"] = os.pathsep.join(
                    [candidate_str, pythonpath] if pythonpath else [candidate_str]
                )
            break


_ensure_backend_on_path()


class CallbackTask(Task):
    """支持任务状态回调的基础任务类"""

    def on_success(self, retval, task_id, args, kwargs):
        """任务成功回调"""
        if isinstance(retval, dict) and retval.get("status") in ("pending_confirmation", "cancelled"):
            # 这两种状态已由任务体自己写库，不能用 success 覆盖
            return
        logger.info(f"[Celery] Task {task_id} succeeded")
        task_state_manager.update_task_state(
            task_id=task_id,
            status="success",
            result=retval,
            completed_at=now_beijing_naive()
        )

        # ✅ 同时写入 SQLite 任务历史（保存7天）
        self._save_to_publish_tasks(task_id, kwargs.get('task_data', {}), status="success", result=retval)

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        """任务失败回调"""
        logger.error(f"[Celery] Task {task_id} failed: {exc}")

        # Celery may report a result-backend/Redis error after the uploader has
        # already published successfully and written the success result to the
        # durable task history. Do not overwrite that terminal success state.
        if self._publish_history_is_successful(task_id):
            logger.warning(
                f"[Celery] Ignoring post-publish infrastructure failure for {task_id}: {exc}"
            )
            return

        task_data = kwargs.get("task_data", {})
        if str(task_data.get("platform")) == "7":
            from platforms.instagram.publish_state import get_attempt, mark_checked

            attempt = get_attempt(task_id)
            if attempt:
                if attempt["outcome"]:
                    _complete_instagram_publish(task_id, task_data, attempt["outcome"])
                else:
                    mark_checked(task_id)
                    _save_instagram_pending(task_id, task_data, attempt.get("diagnostic"))
                    _queue_instagram_check(task_id, task_data)
                return

        diagnostic = getattr(exc, "diagnostic", None)
        result = {"diagnostic": diagnostic} if diagnostic else None
        error_msg = str(exc) if diagnostic else f"{str(exc)}\n{traceback.format_exc()}"

        task_state_manager.update_task_state(
            task_id=task_id,
            status="failed",
            result=result,
            error_message=error_msg,
            completed_at=now_beijing_naive()
        )

        # ✅ 同时写入 SQLite 任务历史
        self._save_to_publish_tasks(task_id, task_data, status="failed", error_message=error_msg, result=result)

        # 验证未完成或事件无法送达时转入人工任务，避免只显示普通发布失败。
        verification_markers = (
            "SMS_VERIFICATION_REQUIRED",
            "SMS_VERIFICATION_FAILED",
            "MANUAL_VERIFICATION_FAILED",
            "VERIFICATION_EVENT_DELIVERY_FAILED",
        )
        if any(marker in str(exc) for marker in verification_markers):
            self._handle_sms_verification(task_id, kwargs.get('task_data', {}), str(exc))

    def _publish_history_is_successful(self, task_id: str) -> bool:
        """Return whether durable publish history already records a real success."""
        try:
            from fastapi_app.db.session import main_db_pool

            with main_db_pool.get_connection() as db:
                row = db.execute(
                    "SELECT status, published_at, result_metrics FROM publish_tasks "
                    "WHERE celery_task_id = ? OR task_id = ? LIMIT 1",
                    (task_id, task_id),
                ).fetchone()

            if not row or row[0] != "success":
                return False
            if row[1]:
                return True
            if not row[2]:
                return False
            payload = json.loads(row[2])
            return isinstance(payload, dict) and payload.get("success") is True
        except Exception as check_error:
            logger.warning(f"[Celery] Could not verify prior publish success for {task_id}: {check_error}")
            return False

    def on_retry(self, exc, task_id, args, kwargs, einfo):
        """任务重试回调"""
        logger.warning(f"[Celery] Task {task_id} retrying: {exc}")
        task_state_manager.update_task_state(
            task_id=task_id,
            status="retry"
        )

    def _handle_sms_verification(self, task_id: str, task_data: Dict, error_message: str = ""):
        """处理发布验证异常 - 转入人工任务库"""
        try:
            from fastapi_app.services.manual_task_manager import manual_task_manager

            platform = task_data.get('platform', 'unknown')
            account_id = task_data.get('account_id', 'unknown')
            account_name = task_data.get('account_name', '')
            material_id = task_data.get('file_id', '')
            title = task_data.get('title', '')
            description = task_data.get('description', '')

            reason = "需要人工安全验证" if "MANUAL_VERIFICATION" in error_message else "需要短信验证码"
            if "VERIFICATION_EVENT_DELIVERY_FAILED" in error_message:
                reason = "验证码弹窗通信失败"

            manual_task_manager.add_task(
                task_id=task_id,
                task_type="publish",
                platform=platform,
                account_id=account_id,
                account_name=account_name,
                material_id=material_id,
                title=title,
                description=description,
                reason=reason,
                metadata=task_data
            )
            logger.info(f"[Celery] Task {task_id} saved to manual tasks")
        except Exception as e:
            logger.error(f"[Celery] Failed to save to manual tasks: {e}")

    def _save_to_publish_tasks(self, task_id: str, task_data: Dict, status: str, result: Any = None, error_message: str = None):
        """保存任务到 SQLite publish_tasks 表（永久保存，用于历史查询和任务恢复）"""
        try:
            from fastapi_app.db.session import main_db_pool

            platform = task_data.get('platform', 'unknown')
            account_id = task_data.get('account_id', 'unknown')
            material_id = task_data.get('file_id', '')
            title = task_data.get('title', '')
            tags = json.dumps(task_data.get('tags', []), ensure_ascii=False) if task_data.get('tags') else None
            result_json = json.dumps(result, ensure_ascii=False, default=str) if result is not None else None
            now = now_beijing_iso()

            # 保存完整的 task_data（JSON 格式），用于任务重试时完整恢复
            task_data_json = json.dumps(task_data, ensure_ascii=False)

            with main_db_pool.get_connection() as db:
                cursor = db.cursor()

                # 检查任务是否已存在（通过 celery_task_id）
                cursor.execute("SELECT task_id FROM publish_tasks WHERE celery_task_id = ?", (task_id,))
                existing = cursor.fetchone()

                if existing:
                    # 更新已有任务
                    cursor.execute(
                        """
                        UPDATE publish_tasks
                        SET status = ?, error_message = ?, updated_at = ?, published_at = ?,
                            completed_at = ?, task_data = ?, result_metrics = ?
                        WHERE celery_task_id = ?
                        """,
                        (
                            status,
                            error_message,
                            now,
                            now if status == "success" else None,
                            now if status != "pending_confirmation" else None,
                            task_data_json,
                            result_json,
                            task_id
                        )
                    )
                else:
                    # 插入新任务（包含完整的 task_data）
                    cursor.execute(
                        """
                        INSERT INTO publish_tasks (
                            celery_task_id, platform, account_id, material_id, title, tags,
                            status, error_message, task_data, priority, created_at, updated_at,
                            published_at, completed_at, result_metrics
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            task_id,
                            str(platform),
                            str(account_id),
                            str(material_id) if material_id else None,
                            title,
                            tags,
                            status,
                            error_message,
                            task_data_json,  # 保存完整的 JSON 数据
                            5,  # 默认优先级
                            now,
                            now,
                            now if status == "success" else None,
                            now if status != "pending_confirmation" else None,
                            result_json,
                        )
                    )

                db.commit()
                logger.debug(f"[Celery] Saved task to SQLite publish_tasks with full task_data: {task_id}")

        except Exception as e:
            logger.error(f"[Celery] Failed to save to publish_tasks: {e}")


@celery_app.task(name="publish.single", base=CallbackTask, bind=True, max_retries=0)
def publish_single_task(self, task_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    单个发布任务（支持动态并发控制）

    Args:
        task_data: 发布任务数据
            - platform: 平台ID (1=小红书, 2=视频号, 3=抖音, 4=快手, 5=B站, 6=TikTok)
            - account_id: 账号ID
            - file_id: 素材ID
            - title: 标题
            - description: 描述
            - tags: 标签列表

    Returns:
        Dict: 执行结果
    """
    task_id = self.request.id
    logger.info(f"[Celery] Starting publish task {task_id}")

    # 更新任务状态为运行中
    task_state_manager.update_task_state(
        task_id=task_id,
        status="running",
        started_at=now_beijing_naive()
    )

    # 提取并发控制参数
    platform_id = task_data.get('platform')
    account_id = task_data.get('account_id')

    # 平台ID映射到平台名称
    PLATFORM_MAP = {
        1: "xiaohongshu",
        2: "channels",
        3: "douyin",
        4: "kuaishou",
        5: "bilibili",
        6: "tiktok",
        7: "instagram",
    }
    platform_name = PLATFORM_MAP.get(int(platform_id)) if platform_id else None

    try:
        raise_if_cancelled(task_id, "执行发布任务前")
        # 使用并发控制器获取执行令牌
        with concurrency_controller.acquire(
            platform=platform_name,
            account_id=str(account_id) if account_id else None,
            task_type="publish",
            owner_task_id=task_id
        ):
            raise_if_cancelled(task_id, "获取账号锁后")
            _ensure_backend_on_path()
            # 动态导入（避免循环依赖）
            from myUtils.batch_publish_service import BatchPublishService

            # 创建临时服务实例执行发布
            service = BatchPublishService(task_manager=None)

            # 执行异步发布逻辑
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                if platform_name == "instagram":
                    from platforms.instagram.publish_state import blocking_attempt, get_attempt

                    attempt = get_attempt(task_id)
                    if attempt:
                        if attempt["outcome"]:
                            _complete_instagram_publish(task_id, task_data, attempt["outcome"])
                            return attempt["outcome"]
                        pending = _save_instagram_pending(task_id, task_data, attempt.get("diagnostic"))
                        _queue_instagram_check(task_id, task_data)
                        return pending
                    if blocking_attempt(task_data):
                        raise RuntimeError("该 Instagram 素材已有发布待确认的任务，请先核对原任务")
                    result = loop.run_until_complete(service.handle_single_publish(task_data, task_id=task_id))
                    if result.get("status") == "pending_confirmation":
                        pending = _save_instagram_pending(task_id, task_data, result.get("diagnostic"))
                        _queue_instagram_check(task_id, task_data)
                        return pending
                    if result.get("success") is True:
                        _complete_instagram_publish(task_id, task_data, result)
                        return result
                else:
                    result = loop.run_until_complete(service.handle_single_publish(task_data, task_id=task_id))
                if not isinstance(result, dict) or result.get("success") is not True:
                    raise RuntimeError("发布器未返回明确的成功结果")
                try:
                    loop.run_until_complete(
                        asyncio.wait_for(_sync_tiktok_page_after_publish(task_data, result), timeout=90)
                    )
                except Exception as sync_exc:
                    logger.warning(
                        f"[TikTok Sync] Post-publish Studio sync skipped without blocking publish success: {sync_exc}"
                    )
            finally:
                loop.close()

            # 更新素材状态为已发布
            if task_data.get('file_id'):
                _update_material_status(task_data)
            _update_publish_task_result(task_id, result, task_data)
            _sync_publish_result_to_analytics(task_data, result)
            task_state_manager.update_task_state(
                task_id=task_id,
                status="success",
                result=result,
                completed_at=now_beijing_naive(),
                error_message=None,
            )

            logger.info(f"[Celery] Task {task_id} completed successfully")
            return result

    except TaskCancelled as cancelled:
        # 用户在检查点取消：不发人工处理，直接以 cancelled 收口
        stage = getattr(cancelled, "stage", "") or "未知阶段"
        logger.warning(f"[Celery] Task {task_id} cancelled at stage={stage}")
        cancelled_result = {
            "status": "cancelled",
            "success": False,
            "message": str(cancelled),
            "cancelled_stage": stage,
        }
        try:
            CallbackTask()._save_to_publish_tasks(
                task_id, task_data, status="cancelled", result=cancelled_result
            )
        except Exception as save_error:
            logger.warning(f"[Celery] Failed to persist cancelled state for {task_id}: {save_error}")
        try:
            task_state_manager.update_task_state(
                task_id=task_id,
                status="cancelled",
                result=cancelled_result,
                completed_at=now_beijing_naive(),
                error_message=str(cancelled),
            )
        except Exception as state_error:
            logger.warning(f"[Celery] Failed to update cancelled state for {task_id}: {state_error}")
        return cancelled_result

    except ConcurrencyLimitException as e:
        # 并发限制异常 - 重新入队
        logger.warning(f"[Celery] Task {task_id} concurrency limited: {e}, retrying...")
        # 延迟重试（5秒后）
        raise self.retry(exc=e, countdown=5, max_retries=3)

    except Exception as e:
        logger.error(f"[Celery] Task {task_id} failed: {e}")
        # 将失败任务转入人工处理
        _save_to_manual_tasks(task_id, task_data, str(e))
        raise


def _save_instagram_pending(task_id, task_data, diagnostic=None, *, message=None):
    result = {
        "status": "pending_confirmation",
        "success": False,
        "message": message or "已提交分享，等待核对 Instagram 作品",
        "diagnostic": diagnostic,
    }
    CallbackTask()._save_to_publish_tasks(task_id, task_data, status=result["status"], result=result)
    task_state_manager.update_task_state(task_id=task_id, status=result["status"], result=result)
    return result


def _complete_instagram_publish(task_id, task_data, result):
    from platforms.instagram.publish_state import finish_attempt

    finish_attempt(task_id, result)
    if task_data.get("file_id"):
        _update_material_status(task_data)
    CallbackTask()._save_to_publish_tasks(task_id, task_data, status="success", result=result)
    _update_publish_task_result(task_id, result, task_data)
    task_state_manager.update_task_state(task_id=task_id, status="success", result=result, completed_at=now_beijing_naive())


def _queue_instagram_check(task_id, task_data, remaining=2):
    try:
        verify_instagram_publish_task.apply_async(args=[task_id, task_data, remaining], countdown=45)
    except Exception:
        logger.warning(f"[Instagram] Could not schedule verification for task {task_id}")


@celery_app.task(name="publish.instagram.verify")
def verify_instagram_publish_task(task_id, task_data, remaining=0):
    from myUtils.cookie_manager import cookie_manager
    from platforms.instagram.analytics import instagram_account_context
    from platforms.instagram.publish_state import claim_check, get_attempt, mark_checked
    from platforms.instagram.upload import check_post

    attempt = get_attempt(task_id)
    if not attempt or attempt["outcome"]:
        return
    if not claim_check(task_id):
        if remaining > 0:
            _queue_instagram_check(task_id, task_data, remaining - 1)
        return

    async def verify():
        account = cookie_manager.get_account_by_id(attempt["account_id"])
        if not account or not account.get("cookie_file"):
            return None
        async with instagram_account_context(account) as (context, _):
            return await check_post(context, account, task_id)

    try:
        match = asyncio.run(asyncio.wait_for(verify(), timeout=40)) if attempt["payload"]["baseline"] is not None else None
    except Exception:
        match = None
    if match:
        _complete_instagram_publish(task_id, task_data, match)
    else:
        if get_attempt(task_id)["outcome"] is None:
            message = ("已核查账号主页，仍待作品确认" if attempt["payload"]["baseline"] is not None
                       else "本次分享缺少提交前的主页记录，请在 Instagram 核对作品")
            _save_instagram_pending(task_id, task_data, attempt.get("diagnostic"),
                                    message=message)
        mark_checked(task_id)
        if remaining > 0 and attempt["payload"]["baseline"] is not None:
            _queue_instagram_check(task_id, task_data, remaining - 1)


@celery_app.task(name="publish.batch", base=CallbackTask, bind=True)
def publish_batch_task(self, batch_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    批量发布任务

    Args:
        batch_data: 批量发布数据
            - items: 发布任务列表
            - batch_id: 批次ID

    Returns:
        Dict: 批量执行结果
    """
    task_id = self.request.id
    batch_id = batch_data.get('batch_id', task_id)
    items = batch_data.get('items', [])

    logger.info(f"[Celery] Starting batch task {task_id}, items: {len(items)}")

    # 更新批次任务状态
    task_state_manager.update_task_state(
        task_id=task_id,
        status="running",
        started_at=now_beijing_naive()
    )

    # 提交所有子任务到 Celery
    sub_task_ids = []
    for item in items:
        # 使用 apply_async 提交任务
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

    logger.info(f"[Celery] Batch {batch_id} submitted {len(sub_task_ids)} sub-tasks")

    return {
        "batch_id": batch_id,
        "task_ids": sub_task_ids,
        "total": len(sub_task_ids),
        "status": "submitted"
    }


def _update_material_status(task_data: Dict):
    """更新素材状态为已发布"""
    try:
        file_id = task_data.get('file_id')
        platform = task_data.get('platform')
        account_id = task_data.get('account_id')

        if not file_id:
            return

        from fastapi_app.db.session import main_db_pool

        with main_db_pool.get_connection() as db:
            cursor = db.cursor()
            cursor.execute(
                """UPDATE file_records
                   SET status = ?, published_at = ?, last_platform = ?, last_accounts = ?
                   WHERE id = ?""",
                ('published', now_beijing_iso(), platform, account_id, file_id)
            )
            db.commit()
            logger.info(f"[Celery] Updated material status: file_id={file_id}")
    except Exception as e:
        logger.error(f"[Celery] Failed to update material status: {e}")


def _sync_publish_result_to_analytics(task_data: Dict, result: Dict[str, Any]):
    """发布成功后，将本次发布结果写入数据中心。"""
    try:
        if not isinstance(result, dict):
            return

        platform = str(task_data.get("platform") or "").strip().lower()
        platform_name = {
            "1": "xiaohongshu",
            "2": "channels",
            "3": "douyin",
            "4": "kuaishou",
            "5": "bilibili",
            "6": "tiktok",
        }.get(platform, platform)
        if platform_name != "tiktok":
            return

        video_id = str(result.get("video_id") or "").strip()
        if not video_id:
            return

        thumbnail = (
            result.get("thumbnail")
            or (result.get("data") or {}).get("thumbnail")
            or task_data.get("thumbnail_path")
            or ""
        )
        title = (
            result.get("title")
            or (result.get("data") or {}).get("title")
            or task_data.get("title")
            or "未命名视频"
        )
        video_url = result.get("video_url") or ""
        publish_date = now_beijing_iso().split("T")[0]

        upsert_video_analytics_by_key(
            ANALYTICS_DB_PATH,
            platform="tiktok",
            video_id=video_id,
            data={
                "task_id": task_data.get("file_id"),
                "account_id": task_data.get("account_id"),
                "video_id": video_id,
                "video_url": video_url,
                "title": str(title).strip() or "未命名视频",
                "thumbnail": thumbnail,
                "publish_date": publish_date,
                "collected_at": now_beijing_iso(),
                "play_count": 0,
                "like_count": 0,
                "comment_count": 0,
                "collect_count": 0,
                "share_count": 0,
                "raw_data": {
                    "source": "publish_success",
                    "task_id": task_data.get("file_id"),
                    "account_id": task_data.get("account_id"),
                },
            },
        )
        logger.info(f"[Celery] Synced TikTok publish result to analytics: {video_id}")
    except Exception as e:
        logger.warning(f"[Celery] Sync publish result to analytics skipped: {e}")


async def _sync_tiktok_page_after_publish(task_data: Dict, result: Dict[str, Any]) -> None:
    """TikTok 发布成功后自动打开 Studio 内容页同步最新作品数据。"""
    try:
        if not isinstance(result, dict) or not result.get("success"):
            return

        platform = str(task_data.get("platform") or "").strip().lower()
        platform_name = {
            "1": "xiaohongshu",
            "2": "channels",
            "3": "douyin",
            "4": "kuaishou",
            "5": "bilibili",
            "6": "tiktok",
        }.get(platform, platform)
        if platform_name != "tiktok":
            return

        account_id = str(task_data.get("account_id") or result.get("account_id") or "").strip()
        cookie_file = str(task_data.get("cookie_file") or "").strip()
        if not account_id:
            logger.warning("[TikTok Sync] Missing account_id after publish; skip Studio sync")
            return

        if not cookie_file:
            try:
                from myUtils.cookie_manager import cookie_manager

                account = cookie_manager.get_account_by_id(account_id) or {}
                cookie_file = str(account.get("cookie_file") or "").strip()
            except Exception as exc:
                logger.warning(f"[TikTok Sync] Failed to resolve cookie_file for {account_id}: {exc}")

        if not cookie_file:
            logger.warning(f"[TikTok Sync] Missing cookie_file for {account_id}; skip Studio sync")
            return

        from myUtils.video_collector import VideoDataCollector

        collector = VideoDataCollector()
        # TikTok Studio 的内容页发布后有延迟，先给平台一点刷新时间。
        await asyncio.sleep(12)
        last_error = None
        for attempt in range(1, 4):
            try:
                sync_result = await collector.collect_tiktok_data(cookie_file, account_id)
                if sync_result.get("success"):
                    logger.info(
                        f"[TikTok Sync] Studio page sync completed after publish: "
                        f"account={account_id}, count={sync_result.get('count')}"
                    )
                    return
                last_error = sync_result.get("error") or sync_result
            except Exception as exc:
                last_error = exc
                logger.warning(f"[TikTok Sync] Studio sync attempt {attempt} failed: {exc}")
            await asyncio.sleep(10)

        logger.warning(f"[TikTok Sync] Studio page sync skipped after retries: {last_error}")
    except Exception as exc:
        logger.warning(f"[TikTok Sync] Unexpected error after publish: {exc}")


def _update_publish_task_result(task_id: str, result: Dict[str, Any], task_data: Dict):
    """把发布成功结果回写到 publish_tasks，方便任务详情和后续对账。"""
    try:
        if not isinstance(result, dict):
            return

        video_id = str(result.get("video_id") or "").strip()
        result_json = json.dumps(result, ensure_ascii=False, default=str)
        now = now_beijing_iso()

        from fastapi_app.db.session import main_db_pool

        with main_db_pool.get_connection() as db:
            cursor = db.cursor()
            cursor.execute("PRAGMA table_info(publish_tasks)")
            columns = {row[1] for row in cursor.fetchall()}

            updates = []
            values = []

            if video_id and "video_id" in columns:
                updates.append("video_id = ?")
                values.append(video_id)

            if "video_url" in columns:
                updates.append("video_url = ?")
                values.append(result.get("video_url") or "")
            if "title" in columns:
                updates.append("title = ?")
                values.append(
                    str(result.get("title") or task_data.get("title") or "未命名视频").strip()
                )
            if "status" in columns:
                updates.append("status = ?")
                values.append("success")
            if "result_metrics" in columns:
                updates.append("result_metrics = ?")
                values.append(result_json)
            if "published_at" in columns:
                updates.append("published_at = ?")
                values.append(now)
            if "completed_at" in columns:
                updates.append("completed_at = ?")
                values.append(now)
            if "error_message" in columns:
                updates.append("error_message = ?")
                values.append(None)
            if "updated_at" in columns:
                updates.append("updated_at = ?")
                values.append(now)

            if not updates:
                return

            cursor.execute(
                f"UPDATE publish_tasks SET {', '.join(updates)} WHERE celery_task_id = ? OR task_id = ?",
                values + [task_id, task_id],
            )
            db.commit()
            logger.info(f"[Celery] Updated publish_tasks result for task {task_id}: video_id={video_id}")
    except Exception as e:
        logger.warning(f"[Celery] Update publish_tasks result skipped: {e}")


def _save_to_manual_tasks(task_id: str, task_data: Dict, error_msg: str):
    """保存失败任务到人工处理库"""
    try:
        from fastapi_app.services.manual_task_manager import manual_task_manager

        platform = task_data.get('platform', 'unknown')
        account_id = task_data.get('account_id', 'unknown')
        account_name = task_data.get('account_name', '')
        material_id = task_data.get('file_id', '')
        title = task_data.get('title', '')
        description = task_data.get('description', '')

        manual_task_manager.add_task(
            task_id=task_id,
            task_type="publish_failed",
            platform=platform,
            account_id=account_id,
            account_name=account_name,
            material_id=material_id,
            title=title,
            description=description,
            reason=f"发布失败: {error_msg}",
            metadata=task_data
        )
        logger.info(f"[Celery] Failed task saved to manual tasks: {task_id}")
    except Exception as e:
        logger.error(f"[Celery] Failed to save to manual tasks: {e}")
