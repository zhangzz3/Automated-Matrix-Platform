"""统一互动任务、线索和监控配置接口。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from fastapi_app.services import interaction_store


router = APIRouter(prefix="/interaction", tags=["互动自动化"])


class InteractionTaskPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    platform: str = Field("douyin", min_length=1, max_length=40)
    account_scope: List[str] = Field(default_factory=list)
    triggers: List[str] = Field(default_factory=lambda: ["dm"])
    filters: Dict[str, Any] = Field(default_factory=dict)
    actions: List[Dict[str, Any]] = Field(default_factory=list)
    agent_id: Optional[int] = None
    enabled: bool = False
    interval_seconds: int = Field(0, ge=0, le=86400)
    daily_limit: int = Field(0, ge=0, le=10000)


class InteractionTaskPatch(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    account_scope: Optional[List[str]] = None
    triggers: Optional[List[str]] = None
    filters: Optional[Dict[str, Any]] = None
    actions: Optional[List[Dict[str, Any]]] = None
    agent_id: Optional[int] = None
    enabled: Optional[bool] = None
    interval_seconds: Optional[int] = Field(None, ge=0, le=86400)
    daily_limit: Optional[int] = Field(None, ge=0, le=10000)


class MonitorConfigPayload(BaseModel):
    enabled: bool
    poll_seconds: int = Field(30, ge=1, le=86400)
    account_limit: int = Field(2, ge=1, le=100)
    conversation_limit: int = Field(20, ge=5, le=500)


class AgentPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    identity: str = Field("", max_length=300)
    profession: str = Field("", max_length=120)
    industry: str = Field("", max_length=120)
    target_customer: str = Field("", max_length=500)
    tone: str = Field("", max_length=300)
    system_prompt: str = Field("", max_length=5000)
    enabled: bool = True


class AgentPatch(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    identity: Optional[str] = Field(None, max_length=300)
    profession: Optional[str] = Field(None, max_length=120)
    industry: Optional[str] = Field(None, max_length=120)
    target_customer: Optional[str] = Field(None, max_length=500)
    tone: Optional[str] = Field(None, max_length=300)
    system_prompt: Optional[str] = Field(None, max_length=5000)
    enabled: Optional[bool] = None


class AgentBindingPayload(BaseModel):
    account_id: str = Field(..., min_length=1, max_length=160)


class LeadPatchPayload(BaseModel):
    status: Optional[str] = Field(None, min_length=1, max_length=40)
    tags: Optional[List[str]] = None


class LeadBatchStatusPayload(BaseModel):
    lead_ids: List[int] = Field(..., min_length=1, max_length=500)
    status: str = Field(..., min_length=1, max_length=40)


def _ok(data: Any) -> Dict[str, Any]:
    return {"success": True, "data": data}


@router.get("/tasks")
async def list_interaction_tasks(enabled: Optional[bool] = None, limit: int = 200) -> Dict[str, Any]:
    items = interaction_store.list_tasks(enabled=enabled, limit=limit)
    return _ok({"items": items, "total": len(items)})


@router.get("/agents")
async def list_interaction_agents(enabled: Optional[bool] = None, limit: int = 200) -> Dict[str, Any]:
    items = interaction_store.list_agents(enabled=enabled, limit=limit)
    return _ok({"items": items, "total": len(items)})


@router.post("/agents")
async def create_interaction_agent(payload: AgentPayload) -> Dict[str, Any]:
    return _ok(interaction_store.create_agent(**payload.model_dump()))


@router.patch("/agents/{agent_id}")
async def update_interaction_agent(agent_id: int, payload: AgentPatch) -> Dict[str, Any]:
    if not interaction_store.get_agent(agent_id):
        raise HTTPException(status_code=404, detail="AI 智能体不存在")
    return _ok(interaction_store.update_agent(agent_id, **payload.model_dump(exclude_unset=True)))


@router.post("/agents/{agent_id}/bindings")
async def bind_interaction_agent(agent_id: int, payload: AgentBindingPayload) -> Dict[str, Any]:
    if not interaction_store.get_agent(agent_id):
        raise HTTPException(status_code=404, detail="AI 智能体不存在")
    return _ok(interaction_store.bind_agent(agent_id, payload.account_id))


@router.delete("/agents/{agent_id}/bindings/{account_id}")
async def unbind_interaction_agent(agent_id: int, account_id: str) -> Dict[str, Any]:
    if not interaction_store.get_agent(agent_id):
        raise HTTPException(status_code=404, detail="AI 智能体不存在")
    return _ok(interaction_store.unbind_agent(agent_id, account_id))


@router.post("/tasks")
async def create_interaction_task(payload: InteractionTaskPayload) -> Dict[str, Any]:
    if not payload.actions:
        raise HTTPException(status_code=400, detail="至少配置一个动作")
    if payload.agent_id and not interaction_store.get_agent(payload.agent_id):
        raise HTTPException(status_code=400, detail="选择的 AI 智能体不存在")
    uses_agent = any(bool(action.get("use_agent")) for action in payload.actions)
    if uses_agent and not payload.agent_id:
        raise HTTPException(status_code=400, detail="使用 AI 生成时必须绑定 AI 智能体")
    invalid = [
        action for action in payload.actions
        if str(action.get("type") or action.get("action") or "").strip().lower() in {"send_dm", "reply_dm"}
        and not bool(action.get("use_agent"))
        and not str(action.get("content") or action.get("template") or "").strip()
    ]
    if invalid:
        raise HTTPException(status_code=400, detail="私信动作必须配置 content 或 template")
    task = interaction_store.create_task(**payload.model_dump())
    return _ok(task)


@router.get("/tasks/{task_id}")
async def get_interaction_task(task_id: int) -> Dict[str, Any]:
    task = interaction_store.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="互动任务不存在")
    return _ok(task)


@router.patch("/tasks/{task_id}")
async def update_interaction_task(task_id: int, payload: InteractionTaskPatch) -> Dict[str, Any]:
    if not interaction_store.get_task(task_id):
        raise HTTPException(status_code=404, detail="互动任务不存在")
    task = interaction_store.update_task(task_id, **payload.model_dump(exclude_unset=True))
    return _ok(task)


@router.get("/leads")
async def list_interaction_leads(
    account_id: Optional[str] = None,
    status: str = "",
    limit: int = 200,
) -> Dict[str, Any]:
    items = interaction_store.list_leads(owner_account_id=account_id, status=status, limit=limit)
    return _ok({"items": items, "total": len(items)})


@router.patch("/leads/{lead_id}")
async def update_interaction_lead(lead_id: int, payload: LeadPatchPayload) -> Dict[str, Any]:
    lead = interaction_store.update_lead(lead_id, **payload.model_dump(exclude_unset=True))
    if not lead:
        raise HTTPException(status_code=404, detail="线索不存在")
    return _ok(lead)


@router.post("/leads/batch-status")
async def batch_update_interaction_leads(payload: LeadBatchStatusPayload) -> Dict[str, Any]:
    updated = 0
    for lead_id in payload.lead_ids:
        if interaction_store.update_lead(lead_id, status=payload.status):
            updated += 1
    return _ok({"updated": updated, "requested": len(payload.lead_ids), "status": payload.status})


@router.get("/notifications")
async def list_interaction_notifications(unread_only: bool = False, limit: int = 100) -> Dict[str, Any]:
    items = interaction_store.list_notifications(unread_only=unread_only, limit=limit)
    return _ok({"items": items, "total": len(items), "unread": len([item for item in items if not item.get("read_at")])})


@router.post("/notifications/{notification_id}/read")
async def mark_interaction_notification_read(notification_id: int) -> Dict[str, Any]:
    if not interaction_store.mark_notification_read(notification_id):
        raise HTTPException(status_code=404, detail="通知不存在")
    return _ok({"id": notification_id, "read": True})


@router.get("/monitor")
async def get_interaction_monitor_config() -> Dict[str, Any]:
    return _ok(interaction_store.get_monitor_config())


@router.put("/monitor")
async def update_interaction_monitor_config(payload: MonitorConfigPayload) -> Dict[str, Any]:
    config = interaction_store.update_monitor_config(**payload.model_dump())
    return _ok({
        **config,
        "restart_required": True,
        "message": "监控配置已保存，重启后端后生效",
    })
