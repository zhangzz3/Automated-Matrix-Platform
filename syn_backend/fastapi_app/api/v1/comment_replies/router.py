from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from fastapi_app.schemas.common import Response
from fastapi_app.services.comment_reply_service import comment_reply_service


router = APIRouter(prefix="/comment-replies", tags=["评论自动回复"])


class DouyinCommentSyncRequest(BaseModel):
    account_id: Optional[str] = Field("all", description="Douyin account_id, or all for every Douyin account")
    video_id: Optional[str] = Field(None, description="Optional aweme_id; empty means recent local videos")
    limit: int = Field(20, ge=1, le=100, description="Max comments per video and max recent videos")
    auto_reply: bool = Field(False, description="Only send replies when matched rules also enable auto_reply")
    ai_reply: bool = Field(False, description="Analyze first-level comments with AI and send only approved low-risk replies")
    auto_delete: bool = Field(False, description="Explicitly allow deletion when matched rules also enable auto_delete")


class RuleCreateRequest(BaseModel):
    platform: str = Field("douyin", description="Currently only douyin is supported")
    account_id: Optional[str] = Field(None, description="Null means all accounts; otherwise one Douyin account_id")
    name: str
    keywords: List[str]
    match_mode: str = Field("any", description="any/all/regex")
    reply_template: str = Field(..., description="Supports {nickname}, {comment}, {video_title}, {account_name}")
    enabled: bool = True
    auto_reply: bool = False
    priority: int = 100
    reply_strategy: str = Field("random", description="random/sequence")


class RuleUpdateRequest(BaseModel):
    account_id: Optional[str] = None
    name: Optional[str] = None
    keywords: Optional[List[str]] = None
    match_mode: Optional[str] = None
    reply_template: Optional[str] = None
    enabled: Optional[bool] = None
    auto_reply: Optional[bool] = None
    priority: Optional[int] = None
    reply_strategy: Optional[str] = None


class DeleteRuleCreateRequest(BaseModel):
    platform: str = Field("douyin", description="Currently only douyin is supported")
    account_id: Optional[str] = Field(None, description="Null means all accounts; otherwise one Douyin account_id")
    name: str
    keywords: List[str]
    match_mode: str = Field("any", description="any/all/regex")
    enabled: bool = True
    auto_delete: bool = False
    priority: int = 100


class DeleteRuleUpdateRequest(BaseModel):
    account_id: Optional[str] = None
    name: Optional[str] = None
    keywords: Optional[List[str]] = None
    match_mode: Optional[str] = None
    enabled: Optional[bool] = None
    auto_delete: Optional[bool] = None
    priority: Optional[int] = None


class ReplyRequest(BaseModel):
    reply_text: str
    send: bool = Field(True, description="False only saves a pending manual reply")


class AutoReplyWorkerRequest(BaseModel):
    account_id: Optional[str] = Field("all", description="Douyin account_id, or all for every Douyin account")
    video_id: Optional[str] = None
    limit: int = Field(20, ge=1, le=100)
    interval_seconds: int = Field(300, ge=60, le=86400)
    ai_reply: bool = Field(False, description="Use AI workflow for first-level comments instead of legacy keyword auto-send")
    auto_delete: bool = Field(False, description="Explicitly allow rule-based deletion during background sync")


class AIProfileSaveRequest(BaseModel):
    summary: str = ""
    facts: List[Any] = Field(default_factory=list)
    faq: List[Any] = Field(default_factory=list)
    forbidden_claims: List[Any] = Field(default_factory=list)
    missing_facts: List[Any] = Field(default_factory=list)
    confidence: float = Field(0, ge=0, le=1)
    approval_status: str = Field("draft", description="draft/review/ready")
    source_text: str = ""


class AICommentAnalyzeRequest(BaseModel):
    queue_for_send: bool = False
    force: bool = False


class AIReplyApproveRequest(BaseModel):
    reply_text: Optional[str] = None
    send_now: bool = False


class DouyinOAuthAuthorizeRequest(BaseModel):
    account_id: str
    redirect_uri: Optional[str] = None
    scope: Optional[str] = None


class DouyinOAuthCallbackRequest(BaseModel):
    code: str
    state: Optional[str] = None
    account_id: Optional[str] = None
    scopes: Optional[str] = None


class DouyinOAuthRefreshRequest(BaseModel):
    account_id: str


@router.get("/health", response_model=Response[Dict[str, Any]])
async def health():
    return Response(success=True, data=comment_reply_service.get_reply_capabilities())


@router.post("/douyin/oauth/authorize", response_model=Response[Dict[str, Any]])
async def create_douyin_oauth_authorize_url(request: DouyinOAuthAuthorizeRequest):
    try:
        result = comment_reply_service.build_douyin_oauth_authorize_url(
            account_id=request.account_id,
            redirect_uri=request.redirect_uri,
            scope=request.scope,
        )
        return Response(success=True, message="抖音开放平台授权链接已生成", data=result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/douyin/oauth/status", response_model=Response[Dict[str, Any]])
async def get_douyin_oauth_status(account_id: str = Query(...)):
    try:
        result = comment_reply_service.get_douyin_oauth_status(account_id)
        return Response(success=True, data=result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/douyin/oauth/callback", response_model=Response[Dict[str, Any]])
async def douyin_oauth_callback_get(
    code: str = Query(...),
    state: Optional[str] = Query(None),
    scopes: Optional[str] = Query(None),
    account_id: Optional[str] = Query(None),
):
    try:
        result = await comment_reply_service.handle_douyin_oauth_callback(
            code=code,
            state=state,
            account_id=account_id,
            scopes=scopes,
        )
        return Response(success=True, message="抖音开放平台授权已完成", data=result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"抖音开放平台授权失败: {exc}")


@router.post("/douyin/oauth/callback", response_model=Response[Dict[str, Any]])
async def douyin_oauth_callback_post(request: DouyinOAuthCallbackRequest):
    try:
        result = await comment_reply_service.handle_douyin_oauth_callback(
            code=request.code,
            state=request.state,
            account_id=request.account_id,
            scopes=request.scopes,
        )
        return Response(success=True, message="抖音开放平台授权已完成", data=result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"抖音开放平台授权失败: {exc}")


@router.post("/douyin/oauth/refresh", response_model=Response[Dict[str, Any]])
async def refresh_douyin_oauth_token(request: DouyinOAuthRefreshRequest):
    try:
        result = await comment_reply_service.refresh_douyin_oauth_token(request.account_id)
        return Response(success=True, message="抖音开放平台访问令牌已刷新", data=result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"抖音开放平台令牌刷新失败：{exc}")


@router.post("/douyin/sync", response_model=Response[Dict[str, Any]])
async def sync_douyin_comments(request: DouyinCommentSyncRequest):
    try:
        result = await comment_reply_service.sync_douyin_comments(
            account_id=request.account_id,
            video_id=request.video_id,
            limit=request.limit,
            auto_reply=request.auto_reply,
            ai_reply=request.ai_reply,
            auto_delete=request.auto_delete,
        )
        return Response(
            success=result.get("sync_status") != "failed",
            message=result.get("error_summary") or "抖音评论同步完成",
            data=result,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"抖音评论同步失败: {exc}")


@router.get("/comments", response_model=Response[Dict[str, Any]])
async def list_comments(
    platform: str = Query("douyin"),
    account_id: Optional[str] = Query(None),
    video_id: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
):
    try:
        result = comment_reply_service.list_comments(
            platform=platform,
            account_id=account_id,
            video_id=video_id,
            status=status,
            limit=limit,
        )
        return Response(success=True, data=result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/ai/profiles/{account_id}/{video_id}", response_model=Response[Dict[str, Any]])
async def get_ai_profile(account_id: str, video_id: str):
    profile = comment_reply_service.get_ai_profile(account_id=account_id, video_id=video_id)
    return Response(success=True, data={"profile": profile})


@router.get("/ai/audit", response_model=Response[Dict[str, Any]])
async def list_ai_audit_logs(
    comment_db_id: Optional[int] = Query(None, ge=1),
    account_id: Optional[str] = Query(None),
    video_id: Optional[str] = Query(None),
    event_type: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=500),
):
    result = comment_reply_service.list_ai_audit_logs(
        comment_db_id=comment_db_id,
        account_id=account_id,
        video_id=video_id,
        event_type=event_type,
        limit=limit,
    )
    return Response(success=True, data=result)


@router.post("/ai/profiles/{account_id}/{video_id}/analyze", response_model=Response[Dict[str, Any]])
async def analyze_ai_profile(account_id: str, video_id: str):
    try:
        profile = await comment_reply_service.analyze_ai_profile(account_id=account_id, video_id=video_id)
        return Response(success=True, message="作品商品画像已生成，确认后才能自动发送", data={"profile": profile})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"作品画像生成失败: {exc}")


@router.put("/ai/profiles/{account_id}/{video_id}", response_model=Response[Dict[str, Any]])
async def save_ai_profile(account_id: str, video_id: str, request: AIProfileSaveRequest):
    try:
        profile = comment_reply_service.save_ai_profile(
            account_id=account_id,
            video_id=video_id,
            profile=request.model_dump(),
        )
        return Response(success=True, message="作品商品画像已保存", data={"profile": profile})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/comments/{comment_id}/ai/analyze", response_model=Response[Dict[str, Any]])
async def analyze_comment_with_ai(comment_id: int, request: AICommentAnalyzeRequest):
    try:
        result = await comment_reply_service.analyze_comment_with_ai(
            comment_id,
            queue_for_send=request.queue_for_send,
            force=request.force,
        )
        return Response(success=True, message="评论 AI 分析完成", data=result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/comments/{comment_id}/ai/approve", response_model=Response[Dict[str, Any]])
async def approve_ai_reply(comment_id: int, request: AIReplyApproveRequest):
    try:
        result = await comment_reply_service.approve_ai_reply(
            comment_id,
            reply_text=request.reply_text,
            send_now=request.send_now,
        )
        execution = result.get("execution") or {}
        if execution.get("sent"):
            message = "AI 回复已发送"
        elif execution.get("failed"):
            message = "AI 回复发送失败，请查看失败原因"
        elif execution.get("retry_scheduled"):
            message = "AI 回复发送失败，已安排重试"
        else:
            message = "AI 回复已进入发送队列"
        return Response(success=True, message=message, data=result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/rules", response_model=Response[Dict[str, Any]])
async def list_rules(platform: str = Query("douyin")):
    try:
        rules = comment_reply_service.list_rules(platform=platform)
        return Response(success=True, data={"total": len(rules), "items": rules})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/rules", response_model=Response[Dict[str, Any]])
async def create_rule(request: RuleCreateRequest):
    try:
        rule = comment_reply_service.create_rule(
            platform=request.platform,
            account_id=request.account_id,
            name=request.name,
            keywords=request.keywords,
            match_mode=request.match_mode,
            reply_template=request.reply_template,
            enabled=request.enabled,
            auto_reply=request.auto_reply,
            priority=request.priority,
            reply_strategy=request.reply_strategy,
        )
        return Response(success=True, message="回复规则已创建", data=rule)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.patch("/rules/{rule_id}", response_model=Response[Dict[str, Any]])
async def update_rule(rule_id: int, request: RuleUpdateRequest):
    try:
        rule = comment_reply_service.update_rule(
            rule_id,
            request.model_dump(exclude_unset=True),
        )
        return Response(success=True, message="回复规则已更新", data=rule)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/rules/{rule_id}", response_model=Response[Dict[str, Any]])
async def delete_rule(rule_id: int):
    deleted = comment_reply_service.delete_rule(rule_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="规则不存在")
    return Response(success=True, message="回复规则已删除", data={"id": rule_id})


@router.get("/delete-rules", response_model=Response[Dict[str, Any]])
async def list_delete_rules(platform: str = Query("douyin")):
    try:
        rules = comment_reply_service.list_delete_rules(platform=platform)
        return Response(success=True, data={"total": len(rules), "items": rules})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/delete-rules", response_model=Response[Dict[str, Any]])
async def create_delete_rule(request: DeleteRuleCreateRequest):
    try:
        rule = comment_reply_service.create_delete_rule(
            platform=request.platform,
            account_id=request.account_id,
            name=request.name,
            keywords=request.keywords,
            match_mode=request.match_mode,
            enabled=request.enabled,
            auto_delete=request.auto_delete,
            priority=request.priority,
        )
        return Response(success=True, message="删除规则已创建", data=rule)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.patch("/delete-rules/{rule_id}", response_model=Response[Dict[str, Any]])
async def update_delete_rule(rule_id: int, request: DeleteRuleUpdateRequest):
    try:
        rule = comment_reply_service.update_delete_rule(
            rule_id,
            request.model_dump(exclude_unset=True),
        )
        return Response(success=True, message="删除规则已更新", data=rule)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/delete-rules/{rule_id}", response_model=Response[Dict[str, Any]])
async def delete_delete_rule(rule_id: int):
    deleted = comment_reply_service.delete_delete_rule(rule_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="删除规则不存在")
    return Response(success=True, message="删除规则已删除", data={"id": rule_id})


@router.get("/auto/status", response_model=Response[Dict[str, Any]])
async def get_auto_reply_status():
    return Response(success=True, data=comment_reply_service.get_auto_reply_status())


@router.post("/auto/start", response_model=Response[Dict[str, Any]])
async def start_auto_reply_worker(request: AutoReplyWorkerRequest):
    try:
        result = await comment_reply_service.start_auto_reply_worker(
            account_id=request.account_id,
            video_id=request.video_id,
            limit=request.limit,
            interval_seconds=request.interval_seconds,
            ai_reply=request.ai_reply,
            auto_delete=request.auto_delete,
        )
        return Response(success=True, message="评论自动回复已启动", data=result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/auto/stop", response_model=Response[Dict[str, Any]])
async def stop_auto_reply_worker():
    result = await comment_reply_service.stop_auto_reply_worker()
    return Response(success=True, message="评论自动回复已停止", data=result)


@router.post("/comments/{comment_id}/reply", response_model=Response[Dict[str, Any]])
async def reply_comment(comment_id: int, request: ReplyRequest):
    try:
        result = await comment_reply_service.reply_to_comment(
            comment_id,
            reply_text=request.reply_text,
            send=request.send,
        )
        sent = bool(result.get("sent"))
        comment = result.get("comment") or {}
        platform_response = result.get("platform_response") if isinstance(result.get("platform_response"), dict) else {}
        if sent:
            if platform_response.get("already_replied"):
                message = "该评论已回复，已跳过重复发送"
            else:
                message = "回复已发送"
        elif request.send:
            message = str(comment.get("reply_error") or "评论回复失败")
        else:
            message = "回复已保存，未发送"
        return Response(success=sent or not request.send, message=message, data=result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"评论回复失败: {exc}")


@router.post("/comments/{comment_id}/delete", response_model=Response[Dict[str, Any]])
async def delete_comment(comment_id: int):
    try:
        result = await comment_reply_service.delete_comment(comment_id)
        deleted = bool(result.get("deleted"))
        comment = result.get("comment") or {}
        message = "评论已删除" if deleted else str(comment.get("delete_error") or "评论删除失败")
        return Response(success=deleted, message=message, data=result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"评论删除失败: {exc}")
