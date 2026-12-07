"""
分布式并发控制器
基于 Redis 实现动态并发控制，支持多维度限流
"""
from __future__ import annotations

import time
import uuid
import json
import asyncio
import threading
from contextlib import asynccontextmanager, contextmanager
from typing import Optional, Dict, Any
from loguru import logger

from fastapi_app.cache.redis_client import get_redis

# 原子获取令牌：Lua 在 Redis 内单线程执行，ZREMRANGEBYSCORE→ZSCORE→ZCARD→ZADD
# 之间不可能被打断，从而消除 "先读计数再写入" 的 TOCTOU 竞态。
# 同一 token 重复获取视为续期（供心跳使用）。
_ACQUIRE_SCRIPT = """
local key = KEYS[1]
local token = ARGV[1]
local expire_at = tonumber(ARGV[2])
local max_count = tonumber(ARGV[3])
local now = tonumber(ARGV[4])
redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
if redis.call('ZSCORE', key, token) then
  redis.call('ZADD', key, expire_at, token)
  redis.call('EXPIRE', key, math.floor(expire_at - now) + 60)
  return 1
end
if redis.call('ZCARD', key) < max_count then
  redis.call('ZADD', key, expire_at, token)
  redis.call('EXPIRE', key, math.floor(expire_at - now) + 60)
  return 1
end
return 0
"""

_RENEW_SCRIPT = """
local score = redis.call('ZSCORE', KEYS[1], ARGV[1])
if not score or tonumber(score) <= tonumber(ARGV[3]) then
  return 0
end
redis.call('ZADD', KEYS[1], 'XX', ARGV[2], ARGV[1])
redis.call('EXPIRE', KEYS[1], math.floor(tonumber(ARGV[2]) - tonumber(ARGV[3])) + 60)
return 1
"""

CAPACITY_PROBE_KEY = "concurrency:capacity_probe"
_RELEASE_PROBE_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


class _TokenHeartbeat:
    """在令牌持有期间定期续期，避免长任务因 TTL 到期而中途丢锁。

    没有续期时，`timeout` 既是"令牌 TTL"又是"最长任务时长"：
    发布/上传类任务一旦超过 TTL，同账号的另一个任务就能进来，
    这正是"养号与发布同时进行"的入口。
    """

    def __init__(self, redis, locks, ttl: int, owner_keys=()):
        self._redis = redis
        self._locks = list(locks)
        self._ttl = ttl
        self._owner_keys = tuple(owner_keys)
        self._stop = threading.Event()
        self._thread = None

    def start(self) -> None:
        if not self._locks:
            return
        self._thread = threading.Thread(
            target=self._run, name="concurrency-heartbeat", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=2.0)
        self._thread = None

    def _run(self) -> None:
        interval = max(1.0, self._ttl / 3.0)
        last = time.time()
        while not self._stop.is_set():
            self._stop.wait(min(interval, 1.0))
            if self._stop.is_set():
                break
            if time.time() - last < interval:
                continue
            last = time.time()
            try:
                now = time.time()
                expire_at = now + self._ttl
                for semaphore_key, token in self._locks:
                    self._redis.eval(
                        _RENEW_SCRIPT, 1, semaphore_key, token, expire_at, now
                    )
                for owner_key in self._owner_keys:
                    self._redis.expire(owner_key, self._ttl + 60)
            except Exception as e:  # 续期失败不中断任务，令牌仍按原 TTL 过期
                logger.warning(f"[Concurrency] Heartbeat renew failed: {e}")


class ConcurrencyController:
    """分布式并发控制器"""

    def __init__(self):
        self.redis = get_redis()
        self.config_key = "concurrency:config"
        self.semaphore_prefix = "concurrency:semaphore:"
        self.stats_prefix = "concurrency:stats:"

    def _get_config(self) -> Dict[str, Any]:
        """获取并发控制配置"""
        if not self.redis:
            return self._apply_capacity(self._default_config())

        try:
            config_json = self.redis.get(self.config_key)
            if config_json:
                import json
                return self._apply_capacity(json.loads(config_json))
        except Exception as e:
            logger.error(f"[Concurrency] Failed to get config: {e}")

        return self._apply_capacity(self._default_config())

    @staticmethod
    def _apply_capacity(config: Dict[str, Any]) -> Dict[str, Any]:
        """global_max 为 0 时，按本机内存自动给出一个安全上限。

        这样客户把并发填成 20，也不会让 16GB 机器一路 OOM：超出的任务会排队
        或被拒（取决于调用方是否允许等待），而不是把整机拖死。
        """
        try:
            if config.get("auto_global_max", True) and int(config.get("global_max", 0) or 0) <= 0:
                from fastapi_app.core.capacity import recommended_concurrent_accounts

                config["global_max"] = recommended_concurrent_accounts()
        except Exception as exc:
            logger.warning(f"[Concurrency] Capacity calculation failed, keeping global_max: {exc}")
        return config

    def _default_config(self) -> Dict[str, Any]:
        """默认配置"""
        return {
            "global_max": 0,            # 0 = 交给 auto_global_max 按内存自动计算
            "auto_global_max": True,    # 关闭它才允许真正的“无上限”
            "platform_max": {           # 平台级并发无限制（所有平台都设为0）
                "douyin": 0,            # 抖音不限制
                "xiaohongshu": 0,       # 小红书不限制
                "kuaishou": 0,
                "bilibili": 0,
                "channels": 0,
                "tiktok": 0
            },
            "account_max": 1,           # 每个账号最大1个并发（防止同账号多个发布流程互相抢页面）
            "task_type_max": {          # 任务类型级并发无限制
                "publish": 0,           # 发布任务不限制
                "batch_publish": 0      # 批量发布任务不限制
            },
            "enabled": True,            # 是否启用并发控制
            "timeout": 1800,            # 令牌超时时间（秒）
            "account_wait_timeout": 5   # 同账号排队最长等待时间（秒）：
                                        # 撞上同账号其它任务时 5 秒内给出明确提示，
                                        # 而不是让用户干等 5 分钟
        }

    def update_config(self, config: Dict[str, Any]) -> bool:
        """更新并发控制配置"""
        if not self.redis:
            return False

        try:
            import json
            self.redis.set(
                self.config_key,
                json.dumps(config, ensure_ascii=False),
                ex=86400 * 30  # 配置保存30天
            )
            logger.info(f"[Concurrency] Config updated: {config}")
            return True
        except Exception as e:
            logger.error(f"[Concurrency] Failed to update config: {e}")
            return False

    @contextmanager
    def acquire(
        self,
        platform: Optional[str] = None,
        account_id: Optional[str] = None,
        task_type: str = "publish",
        timeout: Optional[int] = None,
        owner_task_id: Optional[str] = None
    ):
        """
        获取并发令牌（上下文管理器）

        Args:
            platform: 平台名称（douyin, xiaohongshu等）
            account_id: 账号ID
            task_type: 任务类型
            timeout: 超时时间（秒），None 表示使用配置中的默认值

        Yields:
            bool: 是否成功获取令牌

        Usage:
            with concurrency_controller.acquire(platform="douyin", account_id="123"):
                # 执行任务
                pass
        """
        if self.capacity_probe_active():
            raise ConcurrencyLimitException("本机正在测速，请稍后再启动任务")

        config = self._get_config()

        # 如果未启用并发控制，直接放行
        if not config.get("enabled", True):
            yield True
            return

        if not self.redis:
            raise ConcurrencyLimitException("账号锁服务暂不可用，请稍后重试")

        timeout = timeout or config.get("timeout", 300)
        token = str(uuid.uuid4())
        acquired_locks = []
        heartbeat = None
        owner_context = {
            "owner_task_id": owner_task_id,
            "platform": platform,
            "account_id": account_id,
            "task_type": task_type,
            "created_at": time.time(),
        }

        try:
            # 1. 尝试获取全局并发令牌（0表示无限制）
            global_max = config.get("global_max", 0)
            if global_max > 0:  # 只有大于0才进行限制
                if not self._acquire_semaphore("global", global_max, token, timeout, owner_context):
                    logger.warning(f"[Concurrency] Global limit reached ({global_max}), waiting...")
                    # 等待获取
                    if not self._wait_and_acquire("global", global_max, token, timeout, owner_context, max_wait=30):
                        raise ConcurrencyLimitException("全局并发限制，请稍后重试")
                acquired_locks.append(("global", token))
            else:
                logger.debug("[Concurrency] Global concurrency unlimited (global_max=0)")

            # 2. 尝试获取平台级别令牌
            if platform:
                platform_max = config.get("platform_max", {}).get(platform, 0)
                if platform_max > 0:  # 只有大于0才进行限制
                    semaphore_key = f"platform:{platform}"
                    if not self._acquire_semaphore(semaphore_key, platform_max, token, timeout, owner_context):
                        logger.warning(f"[Concurrency] Platform {platform} limit reached ({platform_max}), waiting...")
                        if not self._wait_and_acquire(semaphore_key, platform_max, token, timeout, owner_context, max_wait=30):
                            raise ConcurrencyLimitException(f"平台 {platform} 并发限制，请稍后重试")
                    acquired_locks.append((semaphore_key, token))

            # 3. 尝试获取账号级别令牌（最严格）
            if account_id:
                account_max = config.get("account_max", 1)
                if account_max > 0:  # 只有大于0才进行限制
                    semaphore_key = f"account:{account_id}"
                    if not self._acquire_semaphore(semaphore_key, account_max, token, timeout, owner_context):
                        logger.warning(f"[Concurrency] Account {account_id} is busy, waiting...")
                        account_wait = int(config.get("account_wait_timeout", timeout))
                        if not self._wait_and_acquire(semaphore_key, account_max, token, timeout, owner_context, max_wait=account_wait):
                            # 带上占用者信息，界面可以直接显示“该账号正在运行中（养号任务）”
                            raise self._busy_error(account_id, task_type)
                    acquired_locks.append((semaphore_key, token))

            # 4. 尝试获取任务类型令牌
            if task_type:
                task_type_max = config.get("task_type_max", {}).get(task_type, 0)
                if task_type_max > 0:  # 只有大于0才进行限制
                    semaphore_key = f"task_type:{task_type}"
                    if not self._acquire_semaphore(semaphore_key, task_type_max, token, timeout, owner_context):
                        logger.warning(f"[Concurrency] Task type {task_type} limit reached ({task_type_max})")
                        if not self._wait_and_acquire(semaphore_key, task_type_max, token, timeout, owner_context, max_wait=30):
                            raise ConcurrencyLimitException(f"任务类型 {task_type} 并发限制")
                    acquired_locks.append((semaphore_key, token))

            # 记录统计信息
            self._record_stats(platform, account_id, task_type, "acquired")

            # 持有期间持续续期：任务跑得比 timeout 久也不会丢锁。
            heartbeat = _TokenHeartbeat(
                self.redis,
                [(f"{self.semaphore_prefix}{key}", token) for key, token in acquired_locks],
                timeout,
                owner_keys=[
                    self._owner_key(f"{self.semaphore_prefix}{key}")
                    for key, _ in acquired_locks
                ],
            )
            heartbeat.start()

            logger.debug(f"[Concurrency] Acquired locks: {acquired_locks}")
            yield True

        except ConcurrencyLimitException:
            raise
        except Exception as e:
            logger.error(f"[Concurrency] Acquire error: {e}")
            raise
        finally:
            if heartbeat is not None:
                heartbeat.stop()

            # 释放所有已获取的令牌
            for semaphore_key, token in acquired_locks:
                self._release_semaphore(semaphore_key, token)

            # 记录统计信息
            if acquired_locks:
                self._record_stats(platform, account_id, task_type, "released")

    def _owner_key(self, semaphore_key: str) -> str:
        return f"{semaphore_key}:owners"

    def _acquire_semaphore(
        self,
        key: str,
        max_count: int,
        token: str,
        timeout: int,
        owner_context: Optional[Dict[str, Any]] = None
    ) -> bool:
        """
        尝试获取信号量令牌

        Args:
            key: 信号量键
            max_count: 最大并发数
            token: 令牌ID
            timeout: 超时时间

        Returns:
            bool: 是否成功获取
        """
        semaphore_key = f"{self.semaphore_prefix}{key}"
        now = time.time()
        expire_time = now + timeout

        try:
            # 原子获取：把"清理过期 → 查计数 → 写入"合并成一次 Lua 调用。
            # 旧实现分三步执行，多进程/多线程下会同时读到旧计数而超卖。
            acquired = self.redis.eval(
                _ACQUIRE_SCRIPT, 1, semaphore_key, token, expire_time, max_count, now
            )
            if acquired:
                if owner_context:
                    self.redis.hset(
                        self._owner_key(semaphore_key),
                        token,
                        json.dumps(owner_context, ensure_ascii=False)
                    )
                    self.redis.expire(self._owner_key(semaphore_key), timeout + 60)
                logger.debug(f"[Concurrency] Acquired {key}")
                return True

            # Lease ownership is independent of the visible task status.
            return False
        except Exception as e:
            logger.error(f"[Concurrency] Acquire semaphore error: {e}")
            self._release_semaphore(key, token)
            raise ConcurrencyLimitException("账号锁服务暂不可用，请稍后重试") from e

    def _wait_and_acquire(
        self,
        key: str,
        max_count: int,
        token: str,
        timeout: int,
        owner_context: Optional[Dict[str, Any]] = None,
        max_wait: int = 30,
        poll_interval: float = 0.5
    ) -> bool:
        """
        等待并获取信号量令牌

        Args:
            key: 信号量键
            max_count: 最大并发数
            token: 令牌ID
            timeout: 令牌超时时间
            max_wait: 最大等待时间（秒）
            poll_interval: 轮询间隔（秒）

        Returns:
            bool: 是否成功获取
        """
        start_time = time.time()
        while time.time() - start_time < max_wait:
            if owner_context and owner_context.get("task_type") == "publish":
                from myUtils.cancellation import raise_if_cancelled

                raise_if_cancelled(owner_context.get("owner_task_id"), "等待发布并发额度")
            if key == "global":
                max_count = int(self._get_config().get("global_max", max_count) or 0)
                if max_count <= 0:
                    return True
            if self._acquire_semaphore(key, max_count, token, timeout, owner_context):
                return True
            time.sleep(poll_interval)

        return False

    def _release_semaphore(self, key: str, token: str):
        """释放信号量令牌"""
        semaphore_key = f"{self.semaphore_prefix}{key}"
        try:
            removed = self.redis.zrem(semaphore_key, token)
            self.redis.hdel(self._owner_key(semaphore_key), token)
            if removed:
                logger.debug(f"[Concurrency] Released {key}")
        except Exception as e:
            logger.error(f"[Concurrency] Release semaphore error: {e}")

    def _record_stats(
        self,
        platform: Optional[str],
        account_id: Optional[str],
        task_type: str,
        action: str
    ):
        """记录并发统计信息"""
        try:
            stats_key = f"{self.stats_prefix}counters"
            self.redis.hincrby(stats_key, f"{action}:total", 1)

            if platform:
                self.redis.hincrby(stats_key, f"{action}:platform:{platform}", 1)

            if task_type:
                self.redis.hincrby(stats_key, f"{action}:task_type:{task_type}", 1)

            # 设置过期时间
            self.redis.expire(stats_key, 86400)  # 保存24小时
        except Exception as e:
            logger.error(f"[Concurrency] Record stats error: {e}")

    def account_holder(self, account_id: Optional[str]) -> Optional[Dict[str, Any]]:
        """返回当前占用该账号的任务信息；无人占用时返回 None。

        用于在界面上显示“该账号正在运行中（发布任务）”，
        而不是只给一句“请稍后重试”。
        """
        if not self.redis or not account_id:
            return None
        try:
            semaphore_key = f"{self.semaphore_prefix}account:{account_id}"
            self.redis.zremrangebyscore(semaphore_key, "-inf", time.time())
            tokens = self.redis.zrange(semaphore_key, 0, -1)
            if not tokens:
                return None
            token = tokens[0]
            raw = self.redis.hget(self._owner_key(semaphore_key), token)
            holder: Dict[str, Any] = {}
            if raw:
                try:
                    holder = json.loads(raw)
                except Exception:
                    holder = {}
            holder["token"] = token
            return holder
        except Exception as e:
            logger.warning(f"[Concurrency] Read account holder failed: {e}")
            return None

    def _busy_error(
        self,
        account_id: Optional[str],
        task_type: str,
        *,
        blocked_key: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> ConcurrencyLimitException:
        """按“卡在哪个维度”给出可读的原因，而不是统一说成“账号正在运行”。"""
        if blocked_key == "global":
            suffix = f"（上限 {limit}）" if limit else ""
            return ConcurrencyLimitException(f"本机并发已达上限{suffix}，请稍后重试")
        if blocked_key and blocked_key.startswith("platform:"):
            name = blocked_key.split(":", 1)[1]
            suffix = f"（上限 {limit}）" if limit else ""
            return ConcurrencyLimitException(f"平台 {name} 并发已达上限{suffix}，请稍后重试")
        if blocked_key and blocked_key.startswith("task_type:"):
            name = blocked_key.split(":", 1)[1]
            suffix = f"（上限 {limit}）" if limit else ""
            return ConcurrencyLimitException(f"“{name}”类型任务并发已达上限{suffix}，请稍后重试")

        holder = self.account_holder(account_id)
        label = _holder_label(holder)
        if account_id and label:
            return AccountBusy(
                f"该账号正在运行中（{label}），请等待其结束后再试",
                account_id=account_id,
                holder=holder,
            )
        if account_id:
            return AccountBusy(
                f"该账号正在运行中（{_TASK_TYPE_LABELS.get(task_type, '其他任务')}占用），请稍后重试",
                account_id=account_id,
                holder=holder,
            )
        return AccountBusy("并发已达上限，请稍后重试", account_id=account_id, holder=holder)

    async def _acquire_in_thread(self, key, limit, token, ttl, owner):
        acquisition = asyncio.create_task(
            asyncio.to_thread(self._acquire_semaphore, key, limit, token, ttl, owner)
        )
        try:
            return await asyncio.shield(acquisition)
        except asyncio.CancelledError:
            def release_late_result(completed):
                if not completed.cancelled() and completed.exception() is None and completed.result():
                    completed.get_loop().run_in_executor(None, self._release_semaphore, key, token)

            acquisition.add_done_callback(release_late_result)
            raise

    @asynccontextmanager
    async def acquire_async(
        self,
        *,
        platform: Optional[str] = None,
        account_id: Optional[str] = None,
        task_type: str = "publish",
        wait: bool = False,
        max_wait: Optional[float] = None,
        poll_interval: float = 0.5,
        account_only: bool = False,
        wait_for_capacity: bool = False,
    ):
        """异步版获取并发令牌（供 asyncio 调用方使用）。

        与同步版 `acquire()` 使用完全相同的 Redis 键，因此
        Celery 里的发布任务与 FastAPI 里的养号任务会互相看见。

        wait=True 时按 poll_interval 轮询等待；wait=False 时一旦被占用
        立刻抛出 `AccountBusy`，调用方可以据此“本轮跳过”。
        """
        if self.capacity_probe_active():
            raise ConcurrencyLimitException("本机正在测速，请稍后再启动任务")

        config = await asyncio.to_thread(self._get_config)
        if not config.get("enabled", True):
            yield True
            return
        if not self.redis:
            raise ConcurrencyLimitException("账号锁服务暂不可用，请稍后重试")

        timeout = int(config.get("timeout", 300) or 300)
        token = str(uuid.uuid4())
        acquired_locks: list[tuple[str, str]] = []
        heartbeat = None
        owner_context = {
            "owner_task_id": None,
            "platform": platform,
            "account_id": account_id,
            "task_type": task_type,
            "created_at": time.time(),
        }

        targets: list[tuple[str, int]] = []
        global_max = int(config.get("global_max", 0) or 0)
        if not account_only and global_max > 0:
            targets.append(("global", global_max))
        if platform and not account_only:
            platform_max = int((config.get("platform_max") or {}).get(platform, 0) or 0)
            if platform_max > 0:
                targets.append((f"platform:{platform}", platform_max))
        if account_id:
            account_max = int(config.get("account_max", 1) or 0)
            if account_max > 0:
                targets.append((f"account:{account_id}", account_max))
        if task_type and not account_only:
            task_type_max = int((config.get("task_type_max") or {}).get(task_type, 0) or 0)
            if task_type_max > 0:
                targets.append((f"task_type:{task_type}", task_type_max))

        deadline = None
        if max_wait is not None:
            deadline = time.time() + max_wait
        elif wait:
            deadline = time.time() + int(config.get("account_wait_timeout", 300) or 300)

        try:
            while True:
                for key, max_count in targets:
                    if key == "global":
                        current_config = await asyncio.to_thread(self._get_config)
                        max_count = int(current_config.get("global_max", 0) or 0)
                        if max_count <= 0:
                            continue
                    if not await self._acquire_in_thread(key, max_count, token, timeout, owner_context):
                        break
                    acquired_locks.append((key, token))
                else:
                    break

                may_wait = wait or (wait_for_capacity and not key.startswith("account:"))
                if not may_wait or (deadline is not None and time.time() >= deadline):
                    raise self._busy_error(account_id, task_type, blocked_key=key, limit=max_count)
                while acquired_locks:
                    acquired_key, acquired_token = acquired_locks[-1]
                    await asyncio.to_thread(self._release_semaphore, acquired_key, acquired_token)
                    acquired_locks.pop()
                await asyncio.sleep(poll_interval)

            await asyncio.to_thread(self._record_stats, platform, account_id, task_type, "acquired")

            heartbeat = _TokenHeartbeat(
                self.redis,
                [(f"{self.semaphore_prefix}{key}", token) for key, _ in acquired_locks],
                timeout,
                owner_keys=[
                    self._owner_key(f"{self.semaphore_prefix}{key}")
                    for key, _ in acquired_locks
                ],
            )
            heartbeat.start()
            logger.debug(f"[Concurrency] Acquired locks (async): {acquired_locks}")
            yield True
        finally:
            if heartbeat is not None:
                heartbeat.stop()
            for key, lock_token in acquired_locks:
                try:
                    await asyncio.to_thread(self._release_semaphore, key, lock_token)
                except Exception as e:
                    logger.error(f"[Concurrency] Async release failed: {e}")
            if acquired_locks:
                await asyncio.to_thread(self._record_stats, platform, account_id, task_type, "released")

    def get_current_usage(self) -> Dict[str, Any]:
        """获取当前并发使用情况"""
        if not self.redis:
            return {}

        config = self._get_config()
        now = time.time()
        usage = {
            "global": {
                "current": 0,
                "max": config.get("global_max", 10)
            },
            "platforms": {},
            "task_types": {}
        }

        try:
            # 全局使用量
            global_key = f"{self.semaphore_prefix}global"
            self.redis.zremrangebyscore(global_key, 0, now)
            usage["global"]["current"] = self.redis.zcard(global_key)

            # 平台使用量
            for platform, max_count in config.get("platform_max", {}).items():
                platform_key = f"{self.semaphore_prefix}platform:{platform}"
                self.redis.zremrangebyscore(platform_key, 0, now)
                usage["platforms"][platform] = {
                    "current": self.redis.zcard(platform_key),
                    "max": max_count
                }

            # 任务类型使用量
            for task_type, max_count in config.get("task_type_max", {}).items():
                task_type_key = f"{self.semaphore_prefix}task_type:{task_type}"
                self.redis.zremrangebyscore(task_type_key, 0, now)
                usage["task_types"][task_type] = {
                    "current": self.redis.zcard(task_type_key),
                    "max": max_count
                }

            return usage
        except Exception as e:
            logger.error(f"[Concurrency] Get usage error: {e}")
            return usage

    def capacity_probe_active(self) -> bool:
        if not self.redis:
            return False
        try:
            return bool(self.redis.exists(CAPACITY_PROBE_KEY))
        except Exception as exc:
            logger.warning(f"[Concurrency] Capacity probe state unavailable: {exc}")
            # The probe endpoint fails closed when it cannot acquire Redis.
            # Existing tasks should remain usable when Redis is temporarily slow.
            return False

    def acquire_capacity_probe_lock(self, ttl_seconds: int = 900) -> Optional[str]:
        if not self.redis:
            return None
        token = str(uuid.uuid4())
        try:
            acquired = self.redis.set(CAPACITY_PROBE_KEY, token, nx=True, ex=max(60, int(ttl_seconds)))
            return token if acquired else None
        except Exception as exc:
            logger.warning(f"[Concurrency] Capacity probe lock failed: {exc}")
            return None

    def release_capacity_probe_lock(self, token: Optional[str]) -> None:
        if not token or not self.redis:
            return
        try:
            self.redis.eval(_RELEASE_PROBE_SCRIPT, 1, CAPACITY_PROBE_KEY, token)
        except Exception as exc:
            logger.warning(f"[Concurrency] Capacity probe unlock failed: {exc}")

    def has_active_leases(self) -> bool:
        """Check global, platform, task-type, and account leases across processes."""
        usage = self.get_current_usage()
        if usage.get("global", {}).get("current", 0) > 0:
            return True
        if any(item.get("current", 0) > 0 for item in usage.get("platforms", {}).values()):
            return True
        if any(item.get("current", 0) > 0 for item in usage.get("task_types", {}).values()):
            return True
        if not self.redis:
            return False
        try:
            now = time.time()
            pattern = f"{self.semaphore_prefix}account:*"
            for key in self.redis.scan_iter(match=pattern):
                self.redis.zremrangebyscore(key, "-inf", now)
                if self.redis.zcard(key) > 0:
                    return True
        except Exception as exc:
            logger.warning(f"[Concurrency] Account lease scan failed: {exc}")
            return True
        return False

    def get_stats(self) -> Dict[str, Any]:
        """获取并发统计信息"""
        if not self.redis:
            return {}

        try:
            stats_key = f"{self.stats_prefix}counters"
            counters = self.redis.hgetall(stats_key)
            return {k: int(v) for k, v in counters.items()}
        except Exception as e:
            logger.error(f"[Concurrency] Get stats error: {e}")
            return {}


class ConcurrencyLimitException(Exception):
    """并发限制异常"""
    pass


_TASK_TYPE_LABELS = {
    "publish": "发布任务",
    "batch_publish": "批量发布任务",
    "warmup": "养号任务",
    "outreach": "搜索引流任务",
}


def _holder_label(holder: Optional[Dict[str, Any]]) -> str:
    """把持有者信息翻译成可以直接显示给用户的中文短语。"""
    if not holder:
        return ""
    task_type = str(holder.get("task_type") or "")
    label = _TASK_TYPE_LABELS.get(task_type)
    if label:
        return label
    return "其他任务" if task_type else ""


class AccountBusy(ConcurrencyLimitException):
    """账号正被其它任务占用。

    `holder` 携带占用者信息（task_type / owner_task_id / platform），
    调用方据此向用户显示“该账号正在运行中（发布任务）”之类的提示。
    """

    def __init__(
        self,
        message: str,
        *,
        account_id: Optional[str] = None,
        holder: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.account_id = account_id
        self.holder = holder or {}
        self.holder_label = _holder_label(self.holder)


# 全局单例
concurrency_controller = ConcurrencyController()
