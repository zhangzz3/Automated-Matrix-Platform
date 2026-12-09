from __future__ import annotations

from typing import Any, Dict, List, Union

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from fastapi_app.schemas.common import Response
from fastapi_app.services.douyin_search_outreach_service import douyin_search_outreach_service
from fastapi_app.services.outreach_scheduler import OutreachScheduleRequest


router = APIRouter(prefix="/douyin-search-outreach", tags=["抖音搜索引流"])


class SearchOutreachTaskCreateRequest(BaseModel):
    class CommentTemplateRequest(BaseModel):
        text: str = Field(..., min_length=1, max_length=300)
        image_paths: List[str] = Field(default_factory=list, max_length=1)

    name: str = Field(..., min_length=1, max_length=100)
    account_id: str = Field(..., min_length=1)
    keywords: List[str] = Field(..., min_length=1, max_length=20)
    comment_templates: List[Union[str, CommentTemplateRequest]] = Field(..., min_length=1, max_length=20)
    max_videos_per_keyword: int = Field(10, ge=1, le=30)
    send_count_per_run: int = Field(3, ge=1, le=20)
    daily_send_limit: int = Field(5, ge=1, le=50)


@router.get("/health", response_model=Response[Dict[str, Any]])
async def health() -> Response[Dict[str, Any]]:
    return Response(success=True, data={"status": "healthy", "module": "douyin_search_outreach"})


@router.get("/tasks", response_model=Response[Dict[str, Any]])
async def list_tasks(limit: int = Query(200, ge=1, le=500)):
    return Response(success=True, data=douyin_search_outreach_service.list_tasks(limit=limit))


@router.post("/tasks", response_model=Response[Dict[str, Any]])
async def create_task(request: SearchOutreachTaskCreateRequest):
    try:
        task = douyin_search_outreach_service.create_task(**request.model_dump())
        return Response(success=True, message="抖音搜索引流任务已创建", data={"task": task})
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/tasks/{task_id}", response_model=Response[Dict[str, Any]])
async def get_task(task_id: int):
    try:
        return Response(success=True, data={"task": douyin_search_outreach_service.get_task(task_id)})
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/tasks/{task_id}", response_model=Response[Dict[str, Any]])
async def delete_task(task_id: int):
    try:
        douyin_search_outreach_service.delete_task(task_id)
        return Response(success=True, message="抖音搜索引流任务已删除", data={"task_id": task_id})
    except ValueError as exc:
        raise HTTPException(status_code=409 if "正在运行" in str(exc) else 404, detail=str(exc)) from exc


@router.get("/tasks/{task_id}/runs", response_model=Response[Dict[str, Any]])
async def list_runs(task_id: int, limit: int = Query(100, ge=1, le=500)):
    try:
        return Response(success=True, data=douyin_search_outreach_service.list_runs(task_id, limit=limit))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/runs", response_model=Response[Dict[str, Any]])
async def run_task(task_id: int):
    try:
        result = await douyin_search_outreach_service.start_task(task_id)
        return Response(
            success=True,
            message="搜索引流任务已启动",
            data=result,
        )
    except ValueError as exc:
        reason = str(exc)
        status = 404 if "不存在" in reason else 409 if "正在运行" in reason or "已有定时计划" in reason else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/schedule", response_model=Response[Dict[str, Any]])
def schedule_task(task_id: int, request: OutreachScheduleRequest):
    try:
        task = douyin_search_outreach_service.set_scheduled_start(task_id, request.scheduled_at)
    except ValueError as exc:
        status = 404 if "不存在" in str(exc) else 409 if "正在运行" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    return Response(success=True, data={"task": task})


@router.post("/runs/{run_id}/stop", response_model=Response[Dict[str, Any]])
async def stop_run(run_id: int):
    try:
        run = await douyin_search_outreach_service.stop_run(run_id)
        return Response(success=True, message="已发送停止指令", data={"run": run})
    except ValueError as exc:
        status = 404 if "不存在" in str(exc) else 409 if "不能停止" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc


@router.get("/runs/{run_id}/results", response_model=Response[Dict[str, Any]])
async def list_results(run_id: int, limit: int = Query(200, ge=1, le=1000)):
    try:
        return Response(success=True, data=douyin_search_outreach_service.list_results(run_id, limit=limit))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/error-screenshot", response_model=Response[Dict[str, Any]])
async def get_error_screenshot(path: str = Query(..., min_length=1)):
    """Return a saved keyword-search failure screenshot as a data URL."""
    from fastapi_app.services.douyin_search_outreach_service import ERROR_DIR
    from fastapi_app.services.error_screenshot_service import (
        ErrorScreenshotError,
        load_error_screenshot,
    )

    try:
        data = load_error_screenshot(path, ERROR_DIR)
    except ErrorScreenshotError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return Response(success=True, data=data)
