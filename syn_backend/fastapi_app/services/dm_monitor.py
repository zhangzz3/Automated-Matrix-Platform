"""Opt-in DM monitoring. Read and persist the same snapshot under one lease."""

from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from fastapi_app.services import interaction_store

POLL_SECONDS = int(os.getenv("DM_POLL_SECONDS", "0") or 0)
# 每轮监控的账号数：每个账号一个常驻页面（共享浏览器时约 250~350MB）
POLL_ACCOUNTS = max(1, int(os.getenv("DM_POLL_ACCOUNTS", "2") or 2))
POLL_LIMIT = max(5, int(os.getenv("DM_POLL_LIMIT", "20") or 20))
MAX_BACKOFF_SECONDS = 300

_state: Dict[str, Any] = {
    "enabled": POLL_SECONDS > 0,
    "interval_seconds": POLL_SECONDS,
    "rounds": 0,
    "changed_rounds": 0,
    "last_round_at": None,
    "last_change_at": None,
    "last_error": "",
    "last_results": [],
    "running": False,
}

# account_id -> 上次快照（用于变化检测）
_signatures: Dict[str, Tuple[Tuple[str, str, str, int], ...]] = {}


def runtime_config() -> Dict[str, Any]:
    """读取持久化配置；环境变量仍可作为首次部署的兼容覆盖。"""
    try:
        config = interaction_store.get_monitor_config()
    except Exception as exc:  # pragma: no cover - database startup failure
        logger.warning(f"[DM] 读取持久化监控配置失败: {exc}")
        config = {}
    env_seconds = int(os.getenv("DM_POLL_SECONDS", "0") or 0)
    if env_seconds > 0:
        config["enabled"] = True
        config["poll_seconds"] = env_seconds
    config.setdefault("enabled", False)
    config.setdefault("poll_seconds", 30)
    config.setdefault("account_limit", 2)
    config.setdefault("conversation_limit", 20)
    return config


def monitor_should_run() -> bool:
    config = runtime_config()
    return bool(config.get("enabled")) and int(config.get("poll_seconds") or 0) > 0


def snapshot() -> Dict[str, Any]:
    state = dict(_state)
    config = runtime_config()
    state.update(
        {
            "enabled": bool(config.get("enabled")),
            "interval_seconds": int(config.get("poll_seconds") or 0),
            "account_limit": int(config.get("account_limit") or 0),
            "conversation_limit": int(config.get("conversation_limit") or 0),
        }
    )
    return state


def candidate_accounts(limit: int = POLL_ACCOUNTS) -> List[str]:
    try:
        from myUtils.cookie_manager import cookie_manager

        rows = cookie_manager.list_unique_flat_accounts() or []
    except Exception as exc:
        logger.warning(f"[DM] 监控读取账号失败: {exc}")
        return []

    accounts: List[str] = []
    for row in rows:
        if str(row.get("platform") or "") != "douyin":
            continue
        account_id = str(row.get("account_id") or "")
        if account_id:
            accounts.append(account_id)
        if len(accounts) >= limit:
            break
    return accounts


def _signature(rows: List[Dict[str, Any]]) -> Tuple[Tuple[str, str, str, int], ...]:
    return tuple(sorted(
        (
            str(row.get("peer_key") or ""),
            str(row.get("peer_nickname") or ""),
            str(row.get("preview") or ""),
            int(row.get("unread_count") or 0),
        )
        for row in rows
    ))


async def poll_once(account_id: str) -> Dict[str, Any]:
    """Compare and persist the same snapshot under the account lease."""
    from fastapi_app.services.dm_service import dm_service

    started = time.perf_counter()
    current = None
    changed_peers: List[str] = []
    new_previews: Dict[str, tuple[str, datetime]] = {}
    config = runtime_config()

    def has_changed(rows: List[Dict[str, Any]]) -> bool:
        nonlocal current
        current = _signature(rows)
        previous = {item[0]: item[1:] for item in _signatures.get(account_id, ())}
        if account_id in _signatures:
            observed_at = datetime.now(timezone.utc)
            for peer_key, _nickname, preview, unread in current:
                prior = previous.get(peer_key)
                if peer_key and preview and unread > 0 and prior is not None and preview != prior[1]:
                    new_previews[peer_key] = (preview.strip(), observed_at)
        changed_peers.extend(
            str(row.get("peer_key") or "")
            for row in rows
            if str(row.get("peer_key") or "")
            and (
                str(row.get("peer_key") or "") not in previous
                or previous[str(row.get("peer_key") or "")] != (
                    str(row.get("peer_nickname") or ""),
                    str(row.get("preview") or ""),
                    int(row.get("unread_count") or 0),
                )
            )
        )
        return current != _signatures.get(account_id)

    try:
        result = await dm_service.scan_account(
            account_id,
            limit=int(config.get("conversation_limit") or POLL_LIMIT),
            light=True,
            should_ingest=has_changed,
        )
    except Exception as exc:
        logger.warning(f"[DM] 监控扫描失败: {exc}")
        result = {"success": False, "error": "scan_failed"}

    automation = {"events": 0, "jobs": 0, "leads": 0, "sent": 0, "uncertain": 0, "failed": 0}
    if result.get("success") and result.get("changed") and current is not None:
        _signatures[account_id] = current
        from fastapi_app.services import dm_store
        from fastapi_app.services.dm_service import dm_service

        # 会话摘要变化只是轻量触发；真正的消息事件仍通过完整会话同步确认。
        for peer_key in dict.fromkeys(changed_peers):
            try:
                conversation = dm_store.get_conversation_by_peer(account_id, peer_key)
            except Exception as exc:
                # 摘要入库成功但本地会话表暂不可读时，不让监控轮次失败；
                # 下一轮会再次尝试绑定会话并同步新增消息。
                logger.warning(f"[DM] 绑定变化会话失败 account={account_id} peer={peer_key}: {exc}")
                continue
            if not conversation:
                continue
            try:
                sync = await dm_service.sync_thread(
                    int(conversation["id"]), limit=60, trigger_automation=True,
                    new_preview=new_previews.get(peer_key),
                )
                for key in ("events", "jobs", "leads"):
                    automation[key] += int((sync.get("automation") or {}).get(key) or 0)
            except Exception as exc:
                logger.warning(f"[DM] 自动化同步失败 account={account_id} peer={peer_key}: {exc}")
        from fastapi_app.services.interaction_service import dispatch_pending_jobs

        sent = await dispatch_pending_jobs()
        for key in ("sent", "uncertain", "failed"):
            automation[key] += int(sent.get(key) or 0)
    return {
        **result,
        "account_id": account_id,
        "automation": automation,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }



async def run_dm_monitor(stop_event: Optional[asyncio.Event] = None) -> None:
    config = runtime_config()
    poll_seconds = max(1, int(config.get("poll_seconds") or 30))
    if not config.get("enabled"):
        logger.info("[DM] 监控未启用（持久化配置 enabled=false）")
        return

    _state["running"] = True
    _signatures.clear()
    logger.info(
        f"[DM] 监控启动 间隔={poll_seconds}s 账号数/轮={int(config.get('account_limit') or POLL_ACCOUNTS)} "
        f"行数={int(config.get('conversation_limit') or POLL_LIMIT)}"
    )
    backoff = poll_seconds
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                break

            accounts = candidate_accounts(int(config.get("account_limit") or POLL_ACCOUNTS))
            results: List[Dict[str, Any]] = []
            failures = 0
            changes = 0
            for account_id in accounts:
                if stop_event is not None and stop_event.is_set():
                    break
                result = await poll_once(account_id)
                results.append(result)
                if not result.get("success") and not result.get("skipped"):
                    failures += 1
                if result.get("changed"):
                    changes += 1
                # 多账号之间稍作间隔，避免同一时刻抢占页面
                if len(accounts) > 1:
                    await asyncio.sleep(0.2)

            _state["rounds"] = int(_state.get("rounds") or 0) + 1
            _state["last_round_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _state["last_results"] = results
            _state["last_error"] = "" if not failures else "部分账号读取失败"
            if changes:
                _state["changed_rounds"] = int(_state.get("changed_rounds") or 0) + 1
                _state["last_change_at"] = _state["last_round_at"]

            if accounts and failures == len(accounts):
                backoff = min(MAX_BACKOFF_SECONDS, max(poll_seconds, backoff * 2))
                logger.warning(f"[DM] 本轮全部失败，{backoff}s 后重试")
            else:
                backoff = poll_seconds

            if stop_event is not None:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                    break
                except asyncio.TimeoutError:
                    continue
            await asyncio.sleep(backoff)
    except asyncio.CancelledError:
        logger.info("[DM] 监控已取消")
        raise
    finally:
        _state["running"] = False
