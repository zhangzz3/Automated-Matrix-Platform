"""私信发送额度：当日上限 + 单轮上限 + 最小间隔。

设计参考阿里山：
- ``getSelfWarmupDmRoundLimit`` / ``formatSelfWarmupDmRoundLimitReason``
  → 每轮有硬上限，并给出可读的停止原因；
- ``hasSafeDmPendingRetry`` / ``suppressImmediateRetry``
  → 达上限或待重试时不硬发。

计数走 Redis（多进程共享：后端 + Celery），Redis 不可用时退化为进程内存。
"""

from __future__ import annotations

import os
import time
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from fastapi_app.core.logger import logger

ENV_DAILY = "SYNAPSE_DM_DAILY_LIMIT"
ENV_ROUND = "SYNAPSE_DM_ROUND_LIMIT"
ENV_MIN_INTERVAL = "SYNAPSE_DM_MIN_INTERVAL_SECONDS"

DEFAULT_DAILY = 20
DEFAULT_ROUND = 10
DEFAULT_MIN_INTERVAL = 8.0

_KEY = "dm:count:{account_id}:{day}"
_memory: Dict[str, Tuple[int, float]] = {}
_memory_last_send: Dict[str, float] = {}


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, default)))
    except Exception:
        return default


def daily_limit() -> int:
    return _env_int(ENV_DAILY, DEFAULT_DAILY)


def round_limit() -> int:
    return _env_int(ENV_ROUND, DEFAULT_ROUND)


def min_interval_seconds() -> float:
    try:
        return max(0.0, float(os.getenv(ENV_MIN_INTERVAL, DEFAULT_MIN_INTERVAL)))
    except Exception:
        return DEFAULT_MIN_INTERVAL


def _today() -> str:
    return datetime.now().strftime("%Y%m%d")


def _redis():
    try:
        from fastapi_app.tasks.concurrency_controller import concurrency_controller

        return concurrency_controller.redis
    except Exception:
        return None


def today_count(account_id: str) -> int:
    key = _KEY.format(account_id=account_id, day=_today())
    client = _redis()
    if client is not None:
        try:
            value = client.get(key)
            return int(value or 0)
        except Exception as exc:
            logger.debug(f"[DM] redis 读取额度失败，退回内存: {exc}")
    value, _at = _memory.get(key, (0, 0.0))
    return int(value)


def bump(account_id: str) -> int:
    """发送成功后计数 +1，返回新值。"""
    key = _KEY.format(account_id=account_id, day=_today())
    client = _redis()
    if client is not None:
        try:
            value = int(client.incr(key))
            if value == 1:
                client.expire(key, 3 * 24 * 3600)
            return value
        except Exception as exc:
            logger.debug(f"[DM] redis 计数失败，退回内存: {exc}")
    value, _at = _memory.get(key, (0, 0.0))
    value += 1
    _memory[key] = (value, time.time())
    return value


def last_send_at(account_id: str) -> Optional[float]:
    key = f"dm:last:{account_id}"
    client = _redis()
    if client is not None:
        try:
            value = client.get(key)
            if value:
                timestamp = float(value)
                _memory_last_send[account_id] = timestamp
                return timestamp
        except Exception as exc:
            logger.debug(f"[DM] redis 读取最近发送时间失败，退回内存: {exc}")
    return _memory_last_send.get(account_id)


def mark_send(account_id: str) -> None:
    timestamp = time.time()
    _memory_last_send[account_id] = timestamp
    client = _redis()
    if client is not None:
        try:
            client.set(f"dm:last:{account_id}", str(timestamp), ex=24 * 3600)
        except Exception as exc:
            logger.debug(f"[DM] redis 写入最近发送时间失败，保留内存值: {exc}")


def check(account_id: str, *, sent_in_round: int = 0) -> Optional[Dict[str, Any]]:
    """发送前检查额度。返回 None 表示允许；否则返回阻断信息。"""
    used = today_count(account_id)
    if used >= daily_limit():
        return {
            "reason": "daily_limit",
            "message": f"该账号今日私信已达上限（{used}/{daily_limit()}），明天再发",
            "used": used,
            "limit": daily_limit(),
        }
    if sent_in_round >= round_limit():
        return {
            "reason": "round_limit",
            "message": f"本轮已达上限（{sent_in_round}/{round_limit()}），停止发送",
            "sent_in_round": sent_in_round,
            "limit": round_limit(),
        }
    last = last_send_at(account_id)
    if last is not None:
        gap = time.time() - last
        if gap < min_interval_seconds():
            return {
                "reason": "min_interval",
                "message": f"距上一条仅 {gap:.1f}s，低于最小间隔 {min_interval_seconds():.0f}s",
                "wait_seconds": round(min_interval_seconds() - gap, 1),
            }
    return None


def snapshot(account_id: str) -> Dict[str, Any]:
    return {
        "account_id": account_id,
        "day": _today(),
        "used_today": today_count(account_id),
        "daily_limit": daily_limit(),
        "round_limit": round_limit(),
        "min_interval_seconds": min_interval_seconds(),
    }
