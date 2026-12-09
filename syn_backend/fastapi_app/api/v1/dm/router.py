"""私信（DM）接口：聚合查看 + 回复。"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from fastapi_app.core.logger import logger
from fastapi_app.services import dm_store
from fastapi_app.services.dm_service import dm_service
from myUtils.dm_result import DmReason, DmResult

router = APIRouter()


class ScanPayload(BaseModel):
    account_id: str = Field(..., min_length=1)
    limit: int = 30


class ReplyPayload(BaseModel):
    conversation_id: int
    content: str = Field(..., min_length=1)
    dry_run: bool = False


class ReplyBatchPayload(BaseModel):
    conversation_id: int
    contents: list[str] = Field(..., min_length=1)
    min_interval: float = Field(1.5, ge=0, le=3600)
    max_interval: float = Field(3.5, ge=0, le=3600)


class SendPayload(BaseModel):
    account_id: str = Field(..., min_length=1)
    peer_url: str = Field(..., min_length=1)
    content: str = Field(..., min_length=1)


def _ok(data: Any) -> Dict[str, Any]:
    return {"success": True, "data": data}


@router.get("/conversations")
async def list_conversations(
    account_id: Optional[str] = None,
    unread_only: bool = False,
    keyword: str = "",
    limit: int = 200,
) -> Dict[str, Any]:
    limit = max(1, min(500, int(limit)))
    rows = dm_store.list_conversations(
        account_id=account_id, unread_only=unread_only, keyword=keyword, limit=limit
    )
    return _ok({"items": rows, "total": len(rows)})


@router.get("/conversations/{conversation_id}/messages")
async def list_messages(conversation_id: int, limit: int = 100) -> Dict[str, Any]:
    conversation = dm_store.get_conversation(conversation_id)
    if not conversation:
        raise HTTPException(status_code=404, detail="会话不存在")
    limit = max(1, min(500, int(limit)))
    return _ok(
        {
            "conversation": conversation,
            "items": dm_store.list_messages(conversation_id, limit=limit),
        }
    )


@router.post("/conversations/{conversation_id}/read")
async def mark_read(conversation_id: int) -> Dict[str, Any]:
    if not dm_store.get_conversation(conversation_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    dm_store.mark_read(conversation_id)
    return _ok({"conversation_id": conversation_id, "unread": 0})


@router.post("/conversations/{conversation_id}/sync-messages")
async def sync_messages(conversation_id: int, limit: int = 60) -> Dict[str, Any]:
    """同步该会话的历史消息（打开会话后调用，用于填充对话内容）。"""
    result = await dm_service.sync_thread(conversation_id, limit=max(10, min(200, limit)))
    if not result.get("success"):
        if result.get("skipped"):
            return _ok(result)
        raise HTTPException(status_code=400, detail=result)
    return _ok(result)


@router.post("/scan")
async def scan(payload: ScanPayload) -> Dict[str, Any]:
    try:
        result = await dm_service.scan_account(payload.account_id, limit=max(1, min(80, payload.limit)))
    except Exception as exc:
        logger.exception(f"[DM] 扫描失败 account={payload.account_id}")
        raise HTTPException(status_code=500, detail={"message": "扫描失败，请查看服务日志"})
    return _ok(result)


@router.post("/reply")
async def reply(payload: ReplyPayload) -> Dict[str, Any]:
    result: DmResult = await dm_service.reply(
        payload.conversation_id, payload.content, dry_run=payload.dry_run
    )
    if result.status.value == "failed" and result.reason == DmReason.TARGET_GONE:
        raise HTTPException(status_code=404, detail=result.as_dict())
    return _ok(result.as_dict())


@router.post("/reply-batch")
async def reply_batch(payload: ReplyBatchPayload) -> Dict[str, Any]:
    contents = [item for item in payload.contents if str(item or "").strip()]
    if not contents:
        raise HTTPException(status_code=400, detail={"message": "内容为空"})
    result = await dm_service.reply_batch(
        payload.conversation_id,
        contents,
        min_interval=payload.min_interval,
        max_interval=payload.max_interval,
    )
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result)
    return _ok(result)


class WarmPayload(BaseModel):
    account_id: str = Field(..., min_length=1)


@router.post("/warm")
async def warm(payload: WarmPayload) -> Dict[str, Any]:
    """预热某账号的私信会话（进入消息中心页时调用，减少首条等待）。"""
    return _ok(await dm_service.warm(payload.account_id))


@router.post("/session/close")
async def close_session(account_id: str) -> Dict[str, Any]:
    from fastapi_app.services.dm_service import session_manager

    closed = await session_manager.close_account(account_id)
    if not closed:
        raise HTTPException(status_code=409, detail="该账号私信会话正在使用，请稍后再关闭")
    return _ok({"account_id": account_id, "closed": True})


@router.post("/send")
async def send(payload: SendPayload) -> Dict[str, Any]:
    result: DmResult = await dm_service.send_to_peer(
        payload.account_id, payload.peer_url, payload.content
    )
    return _ok(result.as_dict())


@router.get("/summary")
async def summary(account_id: Optional[str] = None) -> Dict[str, Any]:
    conversations = dm_store.list_conversations(account_id=account_id, limit=5000)
    return _ok(
        {
            "unread_total": dm_store.count_unread(account_id),
            "unread_conversations": len([item for item in conversations if int(item.get("unread_count") or 0) > 0]),
            "conversations": len(conversations),
            "tasks": dm_store.count_tasks_by_status(account_id),
        }
    )


@router.get("/tasks")
async def list_tasks(account_id: Optional[str] = None, status: str = "", limit: int = 100) -> Dict[str, Any]:
    rows = dm_store.list_tasks(account_id=account_id, status=status, limit=max(1, min(500, int(limit))))
    return _ok({"items": rows, "total": len(rows)})


@router.get("/limits")
async def limits(account_id: str) -> Dict[str, Any]:
    """查看某账号今日私信额度与最近发送时间。"""
    from fastapi_app.services import dm_limits

    return _ok(dm_limits.snapshot(account_id))


@router.get("/monitor")
async def monitor_status() -> Dict[str, Any]:
    """私信监控状态（轮询间隔、最近一轮结果、是否运行中）。"""
    from fastapi_app.services import dm_monitor

    return _ok(dm_monitor.snapshot())


@router.get("/accounts")
async def list_accounts(platform: str = "") -> Dict[str, Any]:
    """可供扫描/发送的账号列表（私信目前只支持抖音）。"""
    from myUtils.cookie_manager import cookie_manager

    rows = cookie_manager.list_unique_flat_accounts() or []
    items = [
        {
            "account_id": str(row.get("account_id") or ""),
            "platform": str(row.get("platform") or ""),
            "name": str(row.get("name") or ""),
            "user_id": str(row.get("user_id") or ""),
        }
        for row in rows
        if str(row.get("account_id") or "")
    ]
    if platform:
        items = [item for item in items if item["platform"] == platform]
    return _ok({"items": items, "total": len(items)})
