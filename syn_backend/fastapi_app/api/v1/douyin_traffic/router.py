from __future__ import annotations

from typing import Any, Dict, List, Optional, Union

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from fastapi_app.schemas.common import Response
from fastapi_app.services.douyin_traffic_reply_service import douyin_traffic_reply_service


router = APIRouter(prefix="/douyin-traffic", tags=["抖音引流评论"])


class CommentTemplateRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=300)
    image_paths: List[str] = Field(default_factory=list, max_length=1)


class TrafficTaskCreateRequest(BaseModel):
    name: str
    account_id: str
    keywords: List[str] = Field(..., min_length=1, max_length=20)
    comment_templates: List[Union[str, CommentTemplateRequest]] = Field(..., min_length=1, max_length=20)
    max_videos_per_keyword: int = Field(10, ge=1, le=30)
    daily_send_limit: int = Field(5, ge=1, le=50)


class TrafficTaskUpdateRequest(BaseModel):
    name: Optional[str] = None
    account_id: Optional[str] = None
    keywords: Optional[List[str]] = Field(None, min_length=1, max_length=20)
    comment_templates: Optional[List[Union[str, CommentTemplateRequest]]] = Field(None, min_length=1, max_length=20)
    max_videos_per_keyword: Optional[int] = Field(None, ge=1, le=30)
    daily_send_limit: Optional[int] = Field(None, ge=1, le=50)


class TrafficQueueRequest(BaseModel):
    video_ids: List[int] = Field(..., min_length=1, max_length=100)
    comment_text: Optional[str] = None


class TrafficCommentsCollectRequest(BaseModel):
    video_ids: List[int] = Field(default_factory=list, max_length=100)
    limit: int = Field(20, ge=1, le=100)


class TrafficCommentsAnalyzeRequest(BaseModel):
    comment_ids: List[int] = Field(..., min_length=1, max_length=100)
    force: bool = False


class TrafficCommentDraftUpdateRequest(BaseModel):
    reply_text: str = Field(..., min_length=1, max_length=300)


class TrafficCommentReplyQueueRequest(BaseModel):
    reply_text: Optional[str] = Field(None, max_length=300)


@router.get("/health", response_model=Response[Dict[str, Any]])
async def health() -> Response[Dict[str, Any]]:
    return Response(success=True, data={"status": "healthy", "module": "douyin_traffic"})


@router.get("/tasks", response_model=Response[Dict[str, Any]])
async def list_tasks(account_id: Optional[str] = Query(None), limit: int = Query(100, ge=1, le=500)):
    return Response(success=True, data=douyin_traffic_reply_service.list_tasks(account_id=account_id, limit=limit))


@router.post("/tasks", response_model=Response[Dict[str, Any]])
async def create_task(request: TrafficTaskCreateRequest):
    try:
        task = douyin_traffic_reply_service.create_task(**request.model_dump())
        return Response(success=True, message="抖音引流任务已创建", data={"task": task})
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/tasks/{task_id}", response_model=Response[Dict[str, Any]])
async def get_task(task_id: int):
    try:
        return Response(success=True, data={"task": douyin_traffic_reply_service.get_task(task_id)})
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.patch("/tasks/{task_id}", response_model=Response[Dict[str, Any]])
async def update_task(task_id: int, request: TrafficTaskUpdateRequest):
    try:
        task = douyin_traffic_reply_service.update_task(task_id, **request.model_dump(exclude_unset=True))
        return Response(success=True, message="引流任务已更新", data={"task": task})
    except ValueError as exc:
        status = 404 if "不存在" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc


@router.delete("/tasks/{task_id}", response_model=Response[Dict[str, Any]])
async def delete_task(task_id: int):
    try:
        douyin_traffic_reply_service.delete_task(task_id)
        return Response(success=True, message="引流任务已删除", data={"task_id": task_id})
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/search", response_model=Response[Dict[str, Any]])
async def search_task(task_id: int):
    try:
        result = await douyin_traffic_reply_service.search_task(task_id)
        return Response(success=True, message=f"搜索完成，共发现 {result['searched_count']} 个视频", data=result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/tasks/{task_id}/videos", response_model=Response[Dict[str, Any]])
async def list_videos(task_id: int, limit: int = Query(500, ge=1, le=1000)):
    try:
        return Response(success=True, data=douyin_traffic_reply_service.list_videos(task_id, limit=limit))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/queue", response_model=Response[Dict[str, Any]])
async def queue_jobs(task_id: int, request: TrafficQueueRequest):
    try:
        result = douyin_traffic_reply_service.queue_jobs(task_id, request.video_ids, request.comment_text)
        return Response(success=True, message=f"已加入 {len(result['created'])} 条待审核任务", data=result)
    except ValueError as exc:
        status = 404 if "不存在" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc


@router.get("/tasks/{task_id}/jobs", response_model=Response[Dict[str, Any]])
async def list_jobs(task_id: int, limit: int = Query(500, ge=1, le=1000)):
    try:
        return Response(success=True, data=douyin_traffic_reply_service.list_jobs(task_id, limit=limit))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/comments/collect", response_model=Response[Dict[str, Any]])
async def collect_comments(task_id: int, request: TrafficCommentsCollectRequest):
    try:
        result = await douyin_traffic_reply_service.collect_comments(
            task_id,
            video_ids=request.video_ids,
            limit=request.limit,
        )
        return Response(
            success=True,
            message=f"评论采集完成，共采集 {result['comments_collected']} 条一级评论",
            data=result,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/tasks/{task_id}/comments", response_model=Response[Dict[str, Any]])
async def list_comments(
    task_id: int,
    status: Optional[str] = Query(None, description="matched/unmatched/excluded"),
    limit: int = Query(500, ge=1, le=1000),
):
    try:
        return Response(
            success=True,
            data=douyin_traffic_reply_service.list_comments(task_id, status=status, limit=limit),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/comments/analyze", response_model=Response[Dict[str, Any]])
async def analyze_comments(task_id: int, request: TrafficCommentsAnalyzeRequest):
    try:
        result = await douyin_traffic_reply_service.analyze_comments(
            task_id,
            comment_ids=request.comment_ids,
            force=request.force,
        )
        return Response(
            success=True,
            message=f"AI 评论分析完成，共处理 {result['analyzed_count']} 条",
            data=result,
        )
    except ValueError as exc:
        status = 404 if "不存在" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.patch(
    "/tasks/{task_id}/comments/{comment_id}/draft",
    response_model=Response[Dict[str, Any]],
)
async def update_comment_draft(
    task_id: int,
    comment_id: int,
    request: TrafficCommentDraftUpdateRequest,
):
    try:
        comment = douyin_traffic_reply_service.update_comment_draft(
            task_id,
            comment_id,
            request.reply_text,
        )
        return Response(success=True, message="回复草稿已保存，等待人工审核", data={"comment": comment})
    except ValueError as exc:
        status = 404 if "不存在" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc


@router.get("/tasks/{task_id}/comment-reply-jobs", response_model=Response[Dict[str, Any]])
async def list_comment_reply_jobs(task_id: int, limit: int = Query(500, ge=1, le=1000)):
    try:
        return Response(
            success=True,
            data=douyin_traffic_reply_service.list_comment_reply_jobs(task_id, limit=limit),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post(
    "/tasks/{task_id}/comments/{comment_id}/reply/queue",
    response_model=Response[Dict[str, Any]],
)
async def queue_comment_reply(
    task_id: int,
    comment_id: int,
    request: TrafficCommentReplyQueueRequest,
):
    try:
        result = douyin_traffic_reply_service.queue_comment_reply(
            task_id,
            comment_id,
            request.reply_text,
        )
        return Response(success=True, message="评论回复已进入发送队列", data=result)
    except ValueError as exc:
        status = 404 if "不存在" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc


@router.post("/comment-reply-jobs/{job_id}/send", response_model=Response[Dict[str, Any]])
async def send_comment_reply_job(job_id: int):
    try:
        result = await douyin_traffic_reply_service.send_comment_reply_job(job_id)
        return Response(success=True, message="评论回复已发送", data=result)
    except ValueError as exc:
        raise HTTPException(status_code=409 if "状态" in str(exc) or "发送" in str(exc) else 400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/comment-reply-jobs/{job_id}/skip", response_model=Response[Dict[str, Any]])
async def skip_comment_reply_job(job_id: int):
    try:
        return Response(
            success=True,
            message="评论回复任务已跳过",
            data={"job": douyin_traffic_reply_service.skip_comment_reply_job(job_id)},
        )
    except ValueError as exc:
        raise HTTPException(status_code=409 if "状态" in str(exc) else 400, detail=str(exc)) from exc


@router.post("/jobs/{job_id}/send", response_model=Response[Dict[str, Any]])
async def send_job(job_id: int):
    try:
        result = await douyin_traffic_reply_service.send_job(job_id)
        return Response(success=True, message="抖音引流评论已发送", data=result)
    except ValueError as exc:
        raise HTTPException(status_code=409 if "重复" in str(exc) or "状态" in str(exc) else 400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/jobs/{job_id}/skip", response_model=Response[Dict[str, Any]])
async def skip_job(job_id: int):
    try:
        return Response(success=True, message="引流评论任务已跳过", data={"job": douyin_traffic_reply_service.skip_job(job_id)})
    except ValueError as exc:
        raise HTTPException(status_code=409 if "状态" in str(exc) else 400, detail=str(exc)) from exc
