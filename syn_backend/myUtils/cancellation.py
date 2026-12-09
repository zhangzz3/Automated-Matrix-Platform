"""协作式任务取消。

Celery 的 ``revoke(terminate=True)`` 只能拦住尚未被 worker 取走的任务；
任务一旦开始执行（尤其在 Windows 线程池下没有子进程可杀），外部就无法
强制终止它。因此运行中的任务必须由业务代码在安全的位置**主动检查**取消
标记，自行收尾。

用法：

    from myUtils.cancellation import raise_if_cancelled, is_cancelled

    raise_if_cancelled(task_id)          # 检查点：已取消则抛出 TaskCancelled

标记存放在 Redis，带 TTL，任务结束后自动过期，不会无限增长。
Redis 不可用时一律视为“未取消”，避免因为缓存故障影响正常发布。
"""

from __future__ import annotations

from contextvars import ContextVar
import os
from typing import Any, Optional

try:  # pragma: no cover - 日志库在打包环境里一定存在
    from loguru import logger
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger(__name__)

KEY_PREFIX = "task:cancel:"
DEFAULT_TTL_SECONDS = 24 * 60 * 60
publish_task_id: ContextVar[Optional[str]] = ContextVar("publish_task_id", default=None)
publish_submitted: ContextVar[bool] = ContextVar("publish_submitted", default=False)

_redis_client: Optional[Any] = None
_redis_checked = False


class TaskCancelled(Exception):
    """任务已被用户取消，调用方应停止后续步骤并收尾。"""

    def __init__(self, task_id: str, stage: str = ""):
        self.task_id = task_id
        self.stage = stage
        message = f"任务已取消（task_id={task_id}）"
        if stage:
            message = f"任务已取消，已停止于：{stage}（task_id={task_id}）"
        super().__init__(message)


def _redis():
    """惰性获取 Redis 客户端；不可用时返回 None。"""
    global _redis_client, _redis_checked
    if _redis_checked:
        return _redis_client
    _redis_checked = True
    try:
        from fastapi_app.cache.redis_client import get_redis

        _redis_client = get_redis()
    except Exception as exc:  # pragma: no cover - 只在配置异常时发生
        logger.warning(f"[Cancellation] Redis unavailable, cancellation disabled: {exc}")
        _redis_client = None
    return _redis_client


def _key(task_id: str) -> str:
    return f"{KEY_PREFIX}{task_id}"


def _ttl() -> int:
    try:
        return max(60, int(os.getenv("TASK_CANCEL_TTL_SECONDS", DEFAULT_TTL_SECONDS)))
    except Exception:
        return DEFAULT_TTL_SECONDS


def request_cancel(task_id: str) -> bool:
    """登记取消请求。返回是否写入成功。"""
    if not task_id:
        return False
    client = _redis()
    if not client:
        return False
    try:
        client.set(_key(task_id), "1", ex=_ttl())
        logger.info(f"[Cancellation] Cancel requested task_id={task_id}")
        return True
    except Exception as exc:
        logger.warning(f"[Cancellation] Failed to record cancel for {task_id}: {exc}")
        return False


def is_cancelled(task_id: Optional[str]) -> bool:
    """查询是否已登记取消。Redis 不可用时返回 False（不影响正常发布）。"""
    if not task_id:
        return False
    client = _redis()
    if not client:
        return False
    try:
        return client.get(_key(task_id)) is not None
    except Exception as exc:
        logger.warning(f"[Cancellation] Failed to read cancel flag for {task_id}: {exc}")
        return False


def clear_cancel(task_id: Optional[str]) -> None:
    """清除取消标记（任务收尾后调用，避免影响同 id 的重试）。"""
    if not task_id:
        return
    client = _redis()
    if not client:
        return
    try:
        client.delete(_key(task_id))
    except Exception as exc:
        logger.warning(f"[Cancellation] Failed to clear cancel flag for {task_id}: {exc}")


def raise_if_cancelled(task_id: Optional[str], stage: str = "") -> None:
    """检查点：任务已取消则抛出 ``TaskCancelled``。

    ``stage`` 描述检查点位置，会出现在错误信息里，便于用户知道停在哪一步。
    """
    task_id = task_id or publish_task_id.get()
    if is_cancelled(task_id):
        logger.info(f"[Cancellation] Aborting task_id={task_id} at stage={stage or 'unknown'}")
        raise TaskCancelled(str(task_id), stage=stage)


def begin_publish_submission(stage: str, task_id: Optional[str] = None) -> None:
    # After a submit has started, confirmation must still run and record its outcome.
    if not publish_submitted.get():
        raise_if_cancelled(task_id, stage)
        if publish_task_id.get():
            publish_submitted.set(True)
