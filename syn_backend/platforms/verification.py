"""
通用验证码处理模块
支持各平台在登录、发布等场景下的短信/图形验证码处理
"""
import asyncio
import json
import logging
import os
import time
from queue import Queue, Empty
from typing import Optional, Dict, Any
from datetime import datetime

logger = logging.getLogger(__name__)

class VerificationManager:
    """验证码管理器 - 统一处理各平台的验证码验证流程"""

    def __init__(self):
        self.otp_events = []  # 待处理的验证码事件列表
        self.input_queues: Dict[str, Queue] = {}  # 账号ID -> 验证码输入队列
        self.redis_events_key = "synapse:verification:otp_events"
        self.redis_pending_ids_key = "synapse:verification:pending_ids"
        self.redis_event_prefix = "synapse:verification:event:"
        self.redis_code_prefix = "synapse:verification:code:"

    @staticmethod
    def _allow_in_memory_fallback() -> bool:
        return os.getenv("SYNAPSE_ALLOW_IN_MEMORY_VERIFICATION", "false").lower() == "true"

    def _redis(self):
        try:
            from fastapi_app.cache.redis_client import get_redis
            return get_redis()
        except Exception as e:
            logger.warning(f"[Verification] Redis unavailable, using in-memory fallback: {e}")
            return None

    def _code_key(self, account_id: str) -> str:
        return f"{self.redis_code_prefix}{account_id}"

    def _event_key(self, account_id: str) -> str:
        return f"{self.redis_event_prefix}{account_id}"

    def request_verification(self,
                           account_id: str,
                           platform: int,
                           message: str = "请输入验证码",
                           code_length: int = 6,
                           account_name: Optional[str] = None,
                           task_title: Optional[str] = None,
                           verification_type: str = "otp") -> Dict[str, Any]:
        """
        发起验证码请求，通知前端弹窗

        Args:
            account_id: 账号ID（用于区分不同的验证请求）
            platform: 平台代码 (1=小红书, 2=视频号, 3=抖音, 4=快手, 5=B站)
            message: 提示信息
            code_length: 验证码长度
            account_name: 账号展示名称
            task_title: 当前发布任务标题

        Returns:
            事件对象
        """
        display_name = account_name or account_id
        # 清理同账号上一次未消费的验证码，避免新弹窗误读旧验证码。
        if account_id in self.input_queues:
            self.input_queues[account_id] = Queue()
        redis = self._redis()
        if redis:
            try:
                redis.delete(self._code_key(account_id))
                redis.delete(self._event_key(account_id))
            except Exception:
                pass

        event = {
            "id": account_id,
            "platform": platform,
            "account": display_name,
            "account_id": account_id,
            "account_name": display_name,
            "message": message,
            "code_length": code_length,
            "verification_type": verification_type,
            "task_title": task_title,
            "timestamp": datetime.now().isoformat()
        }
        last_error: Optional[Exception] = None
        if redis:
            for attempt in range(3):
                try:
                    pipe = redis.pipeline(transaction=True)
                    pipe.setex(self._event_key(account_id), 3600, json.dumps(event, ensure_ascii=False))
                    pipe.sadd(self.redis_pending_ids_key, account_id)
                    pipe.expire(self.redis_pending_ids_key, 3600)
                    pipe.execute()
                    last_error = None
                    break
                except Exception as e:
                    last_error = e
                    logger.warning(
                        f"[Verification] Redis event write failed ({attempt + 1}/3): {e}"
                    )
                    time.sleep(0.2 * (attempt + 1))
        else:
            last_error = RuntimeError("Redis client unavailable")

        if last_error is not None:
            if self._allow_in_memory_fallback():
                logger.warning("[Verification] Using explicitly enabled in-memory fallback")
                self.otp_events.append(event)
            else:
                raise RuntimeError(
                    "VERIFICATION_EVENT_DELIVERY_FAILED: 无法把验证码事件发送到系统界面"
                ) from last_error

        # 确保该账号有对应的输入队列
        if account_id not in self.input_queues:
            self.input_queues[account_id] = Queue()

        logger.info(f"[Verification] Verification request initiated: {account_id} (platform={platform})")
        return event

    async def wait_for_code(self,
                           account_id: str,
                           timeout: int = 120) -> Optional[str]:
        """
        等待用户输入验证码（阻塞式）

        Args:
            account_id: 账号ID
            timeout: 超时时间（秒）

        Returns:
            验证码字符串，超时返回 None
        """
        logger.info(f"[Verification] Waiting for code: {account_id} (timeout={timeout}s)")

        for _ in range(timeout):
            redis = self._redis()
            if redis:
                try:
                    code = redis.get(self._code_key(account_id))
                    if code:
                        redis.delete(self._code_key(account_id))
                        logger.info(f"[Verification] Code received from Redis: {account_id}")
                        return str(code)
                except Exception as e:
                    logger.warning(f"[Verification] Redis code read failed: {e}")
            elif not self._allow_in_memory_fallback():
                raise RuntimeError(
                    "VERIFICATION_EVENT_DELIVERY_FAILED: Redis 不可用，无法跨进程接收验证码"
                )

            if account_id in self.input_queues:
                try:
                    code = self.input_queues[account_id].get(block=False)
                    logger.info(f"[Verification] Code received: {account_id} -> {code}")
                    return code
                except Empty:
                    pass
            await asyncio.sleep(1)

        logger.warning(f"[Verification] Code timeout: {account_id}")
        return None

    def submit_code(self, account_id: str, code: str) -> bool:
        """
        前端提交验证码（通过 /api/v1/verification/submit-code 调用）

        Args:
            account_id: 账号ID
            code: 验证码

        Returns:
            是否成功提交
        """
        redis = self._redis()
        if redis:
            try:
                redis.setex(self._code_key(account_id), 600, code)
                redis.delete(self._event_key(account_id))
                redis.srem(self.redis_pending_ids_key, account_id)
            except Exception as e:
                logger.error(f"[Verification] Redis code submit failed: {e}")
                if not self._allow_in_memory_fallback():
                    return False
        elif not self._allow_in_memory_fallback():
            logger.error("[Verification] Redis unavailable; refusing process-local code submission")
            return False

        if account_id not in self.input_queues:
            self.input_queues[account_id] = Queue()

        self.input_queues[account_id].put(code)
        self.otp_events = [
            event for event in self.otp_events
            if event.get("id") != account_id and event.get("account_id") != account_id
        ]
        logger.info(f"[Verification] Code submitted: {account_id}")
        return True

    def clear_event(self, account_id: str) -> None:
        """仅清除系统弹窗事件，不删除可能已经提交的验证码。"""
        self.otp_events = [
            event for event in self.otp_events
            if event.get("id") != account_id and event.get("account_id") != account_id
        ]
        redis = self._redis()
        if redis:
            try:
                redis.delete(self._event_key(account_id))
                redis.srem(self.redis_pending_ids_key, account_id)
            except Exception as e:
                logger.warning(f"[Verification] Failed to clear event: {e}")

    def get_pending_events(self) -> list:
        """
        获取待处理的验证码事件（前端轮询接口调用）

        Returns:
            事件列表。验证码未提交前事件会持续保留，避免被其他页面/轮询抢先消费。
        """
        redis = self._redis()
        if redis:
            try:
                account_ids = list(redis.smembers(self.redis_pending_ids_key) or [])
                # 兼容旧队列：把旧 rpush 事件迁移成持久事件，不再一次性丢弃。
                legacy_events = redis.lrange(self.redis_events_key, 0, -1) or []
                if legacy_events:
                    redis.delete(self.redis_events_key)
                    for raw in legacy_events:
                        try:
                            event = json.loads(raw)
                            event_account_id = event.get("account_id") or event.get("id")
                            if event_account_id:
                                redis.setex(
                                    self._event_key(event_account_id),
                                    3600,
                                    json.dumps(event, ensure_ascii=False),
                                )
                                redis.sadd(self.redis_pending_ids_key, event_account_id)
                                account_ids.append(event_account_id)
                        except Exception:
                            logger.warning(f"[Verification] Invalid legacy Redis event ignored: {raw}")

                events = []
                seen = set()
                for account_id in account_ids:
                    if account_id in seen:
                        continue
                    seen.add(account_id)
                    raw = redis.get(self._event_key(account_id))
                    if not raw:
                        redis.srem(self.redis_pending_ids_key, account_id)
                        continue
                    try:
                        events.append(json.loads(raw))
                    except Exception:
                        logger.warning(f"[Verification] Invalid Redis event ignored: {raw}")
                        redis.delete(self._event_key(account_id))
                        redis.srem(self.redis_pending_ids_key, account_id)
                return events
            except Exception as e:
                logger.warning(f"[Verification] Redis event read failed: {e}")

        return self.otp_events[:] if self._allow_in_memory_fallback() else []

    def cleanup_queue(self, account_id: str):
        """清理指定账号的验证码队列"""
        if account_id in self.input_queues:
            del self.input_queues[account_id]
            logger.debug(f"[Verification] Queue cleaned: {account_id}")
        redis = self._redis()
        if redis:
            try:
                redis.delete(self._code_key(account_id))
                redis.delete(self._event_key(account_id))
                redis.srem(self.redis_pending_ids_key, account_id)
            except Exception:
                pass


# 全局单例
verification_manager = VerificationManager()
