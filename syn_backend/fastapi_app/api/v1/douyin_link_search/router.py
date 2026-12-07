from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Union

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from fastapi_app.core.config import settings
from fastapi_app.core.logger import logger
from fastapi_app.schemas.common import Response
from fastapi_app.services.douyin_link_search_service import douyin_link_search_service
from fastapi_app.services.link_search_diagnostics import diagnostic_error_signals, read_run_log
from fastapi_app.services.outreach_scheduler import OutreachScheduleRequest

router = APIRouter(prefix="/douyin-link-search", tags=["抖音链接搜索引流"])


class LinkSearchCommentTemplate(BaseModel):
    text: str = Field(..., min_length=1, max_length=300)
    image_paths: List[str] = Field(default_factory=list, max_length=1)


class LinkSearchTaskCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    links: List[str] = Field(..., min_length=1, max_length=50)
    account_ids: List[str] = Field(..., min_length=1, max_length=50)
    comment_templates: List[Union[str, LinkSearchCommentTemplate]] = Field(
        default_factory=list, max_length=20
    )
    parallel_limit: int = Field(3, ge=1, le=10)


@router.get("/health", response_model=Response[Dict[str, Any]])
async def health() -> Response[Dict[str, Any]]:
    return Response(success=True, data={"status": "healthy", "module": "douyin_link_search"})


@router.get("/tasks", response_model=Response[Dict[str, Any]])
async def list_tasks(limit: int = Query(200, ge=1, le=500)):
    return Response(success=True, data=douyin_link_search_service.list_tasks(limit=limit))


@router.post("/tasks", response_model=Response[Dict[str, Any]])
async def create_task(request: LinkSearchTaskCreateRequest):
    try:
        task = await douyin_link_search_service.create_task(**request.model_dump())
        return Response(success=True, message="链接搜索任务已创建", data={"task": task})
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/tasks/{task_id}", response_model=Response[Dict[str, Any]])
async def get_task(task_id: int):
    try:
        return Response(success=True, data={"task": douyin_link_search_service.get_task(task_id)})
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/tasks/{task_id}", response_model=Response[Dict[str, Any]])
async def delete_task(task_id: int):
    try:
        await douyin_link_search_service.close_task_browsers(task_id)
        douyin_link_search_service.delete_task(task_id)
        return Response(success=True, message="链接搜索任务已删除", data={"task_id": task_id})
    except ValueError as exc:
        raise HTTPException(status_code=409 if "正在运行" in str(exc) else 404, detail=str(exc)) from exc


@router.get("/tasks/{task_id}/runs", response_model=Response[Dict[str, Any]])
async def list_runs(task_id: int, limit: int = Query(100, ge=1, le=500)):
    try:
        return Response(success=True, data=douyin_link_search_service.list_runs(task_id, limit=limit))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/runs", response_model=Response[Dict[str, Any]])
async def run_task(task_id: int):
    try:
        result = await douyin_link_search_service.start_task(task_id)
        return Response(success=True, message="链接搜索任务已启动", data=result)
    except ValueError as exc:
        status = 404 if "不存在" in str(exc) else 409 if "正在运行" in str(exc) or "已有" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    except Exception:  # noqa: BLE001 - never expose internal exception text
        logger.exception("链接搜索任务启动失败")
        raise HTTPException(
            status_code=500,
            detail="链接搜索任务启动失败，请查看服务日志",
        )


@router.post("/tasks/{task_id}/schedule", response_model=Response[Dict[str, Any]])
def schedule_task(task_id: int, request: OutreachScheduleRequest):
    try:
        task = douyin_link_search_service.set_scheduled_start(task_id, request.scheduled_at)
    except ValueError as exc:
        status = 404 if "不存在" in str(exc) else 409 if "正在运行" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    return Response(success=True, data={"task": task})


@router.post("/runs/{run_id}/stop", response_model=Response[Dict[str, Any]])
async def stop_run(run_id: int):
    try:
        run = await douyin_link_search_service.stop_run(run_id)
        return Response(success=True, message="已发送停止指令", data={"run": run})
    except ValueError as exc:
        status = 404 if "不存在" in str(exc) else 409 if "不能停止" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc


@router.get("/runs/{run_id}/results", response_model=Response[Dict[str, Any]])
async def list_results(run_id: int, limit: int = Query(500, ge=1, le=2000)):
    try:
        return Response(success=True, data=douyin_link_search_service.list_results(run_id, limit=limit))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/runs/{run_id}/diagnostics", response_model=Response[Dict[str, Any]])
def get_run_diagnostics(run_id: int) -> Response[Dict[str, Any]]:
    try:
        run = douyin_link_search_service.get_run(run_id)
        rows = douyin_link_search_service.list_results(run_id, limit=2000)["items"]
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    log = read_run_log(
        Path(settings.LOG_FILE), run_id, {row["id"] for row in rows}, run["started_at"], run["finished_at"],
    )
    return Response(success=True, data={
        "entries": log["entries"],
        "status": log["status"],
        "partial": log["partial"] or len(rows) < run["total_count"],
        "truncated": log["truncated"],
        "failures": [
            {
                "id": row["id"],
                "updated_at": row["updated_at"],
                "signals": diagnostic_error_signals(row["last_error"]),
                "screenshot_available": bool(row["error_screenshot"]),
            }
            for row in rows if row["status"] == "failed"
        ],
    })


@router.get("/error-screenshot", response_model=Response[Dict[str, Any]])
async def get_error_screenshot(path: str = Query(..., min_length=1)):
    """Return a saved link-search failure screenshot as a data URL."""
    from fastapi_app.services.douyin_link_search_service import ERROR_DIR
    from fastapi_app.services.error_screenshot_service import (
        ErrorScreenshotError,
        load_error_screenshot,
    )

    try:
        data = load_error_screenshot(path, ERROR_DIR)
    except ErrorScreenshotError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return Response(success=True, data=data)
