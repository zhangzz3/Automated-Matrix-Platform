"""
External publishing integration API.

This router is a stable facade for other systems, such as a video creation
service, to upload finished videos and create publishing jobs without coupling
to the frontend's internal request flow.
"""
import os
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import text

from fastapi_app.api.v1.accounts.services import account_service
from fastapi_app.api.v1.files.services import FileService
from fastapi_app.api.v1.publish.services import PublishService, get_publish_service
from fastapi_app.core.config import settings
from fastapi_app.core.exceptions import BadRequestException, NotFoundException
from fastapi_app.core.logger import logger
from fastapi_app.core.timezone_utils import now_beijing_iso
from fastapi_app.db.runtime import mysql_enabled, sa_connection
from fastapi_app.db.session import get_main_db, main_db_pool
from fastapi_app.schemas.common import Response
from fastapi_app.schemas.file import FileUpdate
from myUtils.analytics_db import ensure_analytics_schema
from myUtils.cookie_manager import cookie_manager


router = APIRouter(prefix="/integrations/publisher", tags=["外部发布接口"])


PLATFORM_CODE_MAP = {
    "xiaohongshu": 1,
    "rednote": 1,
    "channels": 2,
    "wechat_channels": 2,
    "douyin": 3,
    "tiktok_cn": 3,
    "kuaishou": 4,
    "bilibili": 5,
    "tiktok": 6,
    "tk": 6,
}

PLATFORM_NAME_BY_CODE = {
    "1": "xiaohongshu",
    "2": "channels",
    "3": "douyin",
    "4": "kuaishou",
    "5": "bilibili",
    "6": "tiktok",
}

ANALYTICS_DB_PATH = Path(settings.DATABASE_PATH)
WORK_SYNC_PLATFORMS = {"douyin", "xiaohongshu", "kuaishou", "tiktok"}


def require_publish_api_key(
    api_key: Optional[str] = Header(None, alias="X-Synapse-Api-Key"),
) -> None:
    expected = (settings.PUBLISH_API_KEY or "").strip()
    if not expected:
        return
    if api_key != expected:
        raise HTTPException(status_code=401, detail="无效的发布接口密钥")


def get_file_service() -> FileService:
    return FileService()


async def get_db():
    with main_db_pool.get_connection() as conn:
        yield conn


def normalize_platform(platform: Optional[int | str]) -> Optional[int]:
    if platform is None or platform == "":
        return None
    if isinstance(platform, int):
        if platform < 1 or platform > 6:
            raise BadRequestException("platform 必须在 1-6 之间")
        return platform

    value = str(platform).strip().lower()
    if value.isdigit():
        code = int(value)
        if code < 1 or code > 6:
            raise BadRequestException("platform 必须在 1-6 之间")
        return code

    code = PLATFORM_CODE_MAP.get(value)
    if not code:
        raise BadRequestException(f"不支持的平台: {platform}")
    return code


def normalize_platform_name(platform: Optional[int | str]) -> str:
    code = normalize_platform(platform)
    if code is not None:
        return PLATFORM_NAME_BY_CODE.get(str(code), str(platform).lower())
    return str(platform or "").strip().lower()


def _safe_int(value: Any) -> int:
    try:
        return int(float(value or 0))
    except Exception:
        return 0


def _analytics_conn() -> sqlite3.Connection:
    ensure_analytics_schema(ANALYTICS_DB_PATH)
    conn = sqlite3.connect(ANALYTICS_DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _find_account(account_id: str, platform: Optional[str] = None) -> Dict[str, Any]:
    expected_platform = (platform or "").strip().lower()
    for account in cookie_manager.list_flat_accounts():
        if str(account.get("account_id") or "") != str(account_id):
            continue
        if expected_platform and str(account.get("platform") or "").lower() != expected_platform:
            raise HTTPException(
                status_code=400,
                detail=f"账号 {account_id} 属于 {account.get('platform')}，不是 {expected_platform}",
            )
        if not account.get("cookie_file"):
            raise HTTPException(status_code=400, detail=f"账号 {account_id} 缺少 cookie_file")
        return account
    raise HTTPException(status_code=404, detail=f"账号不存在: {account_id}")


def _format_work(row: Dict[str, Any], source_task_id: Optional[str] = None) -> Dict[str, Any]:
    return {
        "platform_video_id": row.get("video_id") or "",
        "title": row.get("title") or "",
        "account_id": str(row.get("account_id") or ""),
        "platform": row.get("platform") or "",
        "video_url": row.get("video_url") or "",
        "thumbnail": row.get("thumbnail") or "",
        "play_count": _safe_int(row.get("play_count")),
        "like_count": _safe_int(row.get("like_count")),
        "comment_count": _safe_int(row.get("comment_count")),
        "share_count": _safe_int(row.get("share_count")),
        "collect_count": _safe_int(row.get("collect_count")),
        "publish_time": row.get("publish_date") or "",
        "last_sync_at": row.get("collected_at") or row.get("last_updated") or "",
        "source_task_id": source_task_id or row.get("source_task_id") or "",
    }


def _list_works(platform: str, account_id: str, limit: int) -> List[Dict[str, Any]]:
    with _analytics_conn() as conn:
        rows = conn.execute(
            """
            SELECT *
            FROM video_analytics
            WHERE platform = ? AND account_id = ?
            ORDER BY COALESCE(publish_date, collected_at, last_updated) DESC, id DESC
            LIMIT ?
            """,
            (platform, account_id, limit),
        ).fetchall()
    return [dict(row) for row in rows]


def _get_publish_task(task_id: str, db) -> Optional[Dict[str, Any]]:
    if mysql_enabled():
        with sa_connection() as conn:
            row = conn.execute(
                text("SELECT * FROM publish_tasks WHERE celery_task_id = :task_id OR task_id = :task_id"),
                {"task_id": task_id},
            ).mappings().first()
            return dict(row) if row else None

    cursor = db.cursor()
    cursor.execute(
        "SELECT * FROM publish_tasks WHERE celery_task_id = ? OR task_id = ?",
        (task_id, task_id),
    )
    row = cursor.fetchone()
    return dict(row) if row else None


def _publish_task_platform_name(task: Dict[str, Any]) -> str:
    raw = str(task.get("platform") or "").strip().lower()
    return PLATFORM_NAME_BY_CODE.get(raw, raw)


def _find_work_for_task(task: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    platform = _publish_task_platform_name(task)
    account_id = str(task.get("account_id") or "")
    video_id = str(task.get("video_id") or task.get("platform_video_id") or "").strip()
    title = str(task.get("title") or "").strip()

    with _analytics_conn() as conn:
        if video_id:
            row = conn.execute(
                """
                SELECT *
                FROM video_analytics
                WHERE platform = ? AND account_id = ? AND video_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (platform, account_id, video_id),
            ).fetchone()
            if row:
                return dict(row)

        if title:
            row = conn.execute(
                """
                SELECT *
                FROM video_analytics
                WHERE platform = ?
                  AND account_id = ?
                  AND COALESCE(title, '') != ''
                  AND (title = ? OR title LIKE ? OR ? LIKE '%' || title || '%')
                ORDER BY
                  CASE
                    WHEN title = ? THEN 0
                    WHEN title LIKE ? THEN 1
                    ELSE 2
                  END,
                  COALESCE(publish_date, collected_at, last_updated) DESC,
                  id DESC
                LIMIT 1
                """,
                (platform, account_id, title, f"%{title}%", title, title, f"%{title}%"),
            ).fetchone()
            if row:
                return dict(row)

        row = conn.execute(
            """
            SELECT *
            FROM video_analytics
            WHERE platform = ? AND account_id = ?
            ORDER BY COALESCE(publish_date, collected_at, last_updated) DESC, id DESC
            LIMIT 1
            """,
            (platform, account_id),
        ).fetchone()
        return dict(row) if row else None


def _count_matched_publish_jobs(platform: str, account_id: str) -> int:
    if mysql_enabled():
        with sa_connection() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT COUNT(*) AS c
                    FROM publish_tasks
                    WHERE account_id = :account_id
                      AND (platform = :platform OR platform = :platform_code)
                      AND (video_id IS NOT NULL AND video_id != '')
                    """
                ),
                {
                    "account_id": account_id,
                    "platform": platform,
                    "platform_code": str(PLATFORM_CODE_MAP.get(platform, "")),
                },
            ).mappings().first()
            return _safe_int((row or {}).get("c"))

    with sqlite3.connect(settings.DATABASE_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(publish_tasks)")
        columns = {row[1] for row in cursor.fetchall()}
        if "video_id" not in columns:
            return 0
        cursor.execute(
            """
            SELECT COUNT(*)
            FROM publish_tasks
            WHERE account_id = ?
              AND (platform = ? OR platform = ?)
              AND (video_id IS NOT NULL AND video_id != '')
            """,
            (account_id, platform, str(PLATFORM_CODE_MAP.get(platform, ""))),
        )
        return _safe_int(cursor.fetchone()[0])


class PublishJobRequest(BaseModel):
    file_ids: List[int] = Field(..., min_length=1, description="素材ID列表")
    accounts: List[str] = Field(..., min_length=1, description="发布账号ID列表")
    platform: Optional[int | str] = Field(None, description="平台代码或平台名，不填则按账号平台自动处理")
    title: str = Field(..., min_length=1, description="发布标题")
    description: Optional[str] = Field(None, description="发布描述")
    topics: List[str] = Field(default_factory=list, description="话题/标签")
    cover_path: Optional[str] = Field(None, description="封面路径")
    scheduled_time: Optional[str] = Field(None, description="定时发布时间，格式建议 YYYY-MM-DD HH:mm")
    interval_control_enabled: bool = Field(False, description="是否启用发布间隔")
    interval_mode: Optional[Literal["account_first", "video_first"]] = None
    interval_seconds: int = Field(300, ge=0, le=24 * 60 * 60)
    random_offset: int = Field(0, ge=0, le=3600)
    assignment_strategy: Literal[
        "one_per_account",
        "all_per_account",
        "cross_platform_all",
        "per_platform_custom",
    ] = "all_per_account"
    one_per_account_mode: Literal["random", "round_robin", "sequential"] = "random"
    allow_duplicate_publish: bool = False
    dedup_window_days: int = Field(7, ge=0, le=365)
    priority: int = Field(5, ge=1, le=10)
    external_job_id: Optional[str] = Field(None, description="外部系统自己的任务ID，便于对账")


class WorksSyncRequest(BaseModel):
    platform: str = Field(..., description="平台名称：douyin/xiaohongshu/kuaishou")
    account_id: str = Field(..., description="账号ID")
    limit: int = Field(20, ge=1, le=200, description="返回和统计时使用的作品数量上限")


@router.get("/health", response_model=Response[Dict[str, Any]])
async def integration_health(_: None = Depends(require_publish_api_key)):
    return Response(
        success=True,
        message="外部发布接口可用",
        data={
            "service": "publisher",
            "api_key_enabled": bool((settings.PUBLISH_API_KEY or "").strip()),
            "upload_endpoint": "/api/v1/integrations/publisher/videos",
            "publish_endpoint": "/api/v1/integrations/publisher/publish-jobs",
        },
    )


@router.get("/accounts", response_model=Response[Dict[str, Any]])
async def integration_accounts(
    platform: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 1000,
    _: None = Depends(require_publish_api_key),
):
    try:
        result = await account_service.list_accounts(platform, status, 0, limit)
        return Response(success=True, data=result)
    except Exception as exc:
        logger.error(f"[IntegrationAPI] list accounts failed: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/videos", response_model=Response[Dict[str, Any]])
async def upload_video_for_integration(
    file: UploadFile = File(..., description="视频文件"),
    filename: Optional[str] = Form(None, description="显示文件名"),
    title: Optional[str] = Form(None, description="视频标题"),
    description: Optional[str] = Form(None, description="视频描述"),
    tags: Optional[str] = Form(None, description="标签，逗号分隔或普通文本"),
    note: Optional[str] = Form(None, description="备注"),
    group: Optional[str] = Form("external", description="素材分组"),
    _: None = Depends(require_publish_api_key),
    db=Depends(get_db),
    service: FileService = Depends(get_file_service),
):
    file_path: Optional[Path] = None
    try:
        if not file.filename:
            raise BadRequestException("文件名不能为空")

        content = await file.read()
        filesize_mb = len(content) / (1024 * 1024)
        if filesize_mb > 160:
            raise BadRequestException(f"文件过大: {filesize_mb:.2f}MB，限制160MB")
        if not service.validate_disk_space(filesize_mb):
            raise BadRequestException("磁盘空间不足")

        display_filename = Path(filename.strip()).name if filename and filename.strip() else file.filename
        if not Path(display_filename).suffix:
            display_filename = f"{display_filename}{Path(file.filename).suffix}"

        unique_filename = f"{uuid.uuid4()}{Path(file.filename).suffix}"
        file_path = Path(settings.VIDEO_FILES_DIR) / unique_filename
        with open(file_path, "wb") as fh:
            fh.write(content)

        file_id = await service.save_file_record(
            db,
            filename=display_filename,
            file_path=unique_filename,
            filesize_mb=filesize_mb,
            note=note,
            group_name=group,
        )

        update = FileUpdate(
            title=title if title is not None else Path(display_filename).stem,
            description=description,
            tags=tags,
        )
        await service.update_file(db, file_id, update)

        cover_path = None
        try:
            cover_path = await service.ensure_first_frame(db, file_id)
        except Exception as exc:
            logger.warning(f"[IntegrationAPI] first frame generation skipped: {exc}")

        return Response(
            success=True,
            message="视频已上传为发布素材",
            data={
                "file_id": file_id,
                "filename": display_filename,
                "size_mb": round(filesize_mb, 2),
                "group": group,
                "cover_path": cover_path,
            },
        )
    except (BadRequestException, NotFoundException) as exc:
        if file_path and file_path.exists():
            os.remove(file_path)
        raise HTTPException(status_code=getattr(exc, "status_code", 400), detail=str(exc))
    except Exception as exc:
        if file_path and file_path.exists():
            os.remove(file_path)
        logger.error(f"[IntegrationAPI] upload video failed: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"上传失败: {exc}")


@router.post("/publish-jobs", response_model=Response[Dict[str, Any]])
async def create_publish_job(
    request: PublishJobRequest,
    _: None = Depends(require_publish_api_key),
    db=Depends(get_main_db),
    service: PublishService = Depends(get_publish_service),
):
    try:
        result = await service.publish_batch(
            db=db,
            file_ids=request.file_ids,
            accounts=request.accounts,
            platform=normalize_platform(request.platform),
            title=request.title,
            description=request.description,
            topics=request.topics,
            cover_path=request.cover_path,
            scheduled_time=request.scheduled_time,
            interval_control_enabled=request.interval_control_enabled,
            interval_mode=request.interval_mode,
            interval_seconds=request.interval_seconds,
            random_offset=request.random_offset,
            priority=request.priority,
            assignment_strategy=request.assignment_strategy,
            one_per_account_mode=request.one_per_account_mode,
            allow_duplicate_publish=request.allow_duplicate_publish,
            dedup_window_days=request.dedup_window_days,
        )
        task_ids = [task.get("task_id") for task in (result.get("tasks") or []) if task.get("task_id")]
        return Response(
            success=True,
            message=f"发布任务已创建: 成功 {result.get('success_count', 0)}, 失败 {result.get('failed_count', 0)}",
            data={
                "external_job_id": request.external_job_id,
                "task_ids": task_ids,
                "success_count": result.get("success_count", 0),
                "failed_count": result.get("failed_count", 0),
                "raw": result,
            },
        )
    except (BadRequestException, NotFoundException) as exc:
        raise HTTPException(status_code=getattr(exc, "status_code", 400), detail=str(exc))
    except Exception as exc:
        logger.error(f"[IntegrationAPI] create publish job failed: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"创建发布任务失败: {exc}")


@router.post("/works/sync", response_model=Response[Dict[str, Any]])
async def sync_account_works(
    request: WorksSyncRequest,
    _: None = Depends(require_publish_api_key),
):
    platform = normalize_platform_name(request.platform)
    if platform not in WORK_SYNC_PLATFORMS:
        supported = ", ".join(sorted(WORK_SYNC_PLATFORMS))
        raise HTTPException(status_code=501, detail=f"当前外部作品同步接口暂只支持: {supported}")

    _find_account(request.account_id, platform)

    try:
        from myUtils.video_collector import collector

        result = await collector.collect_all_accounts(
            account_ids=[request.account_id],
            platform_filter=platform,
        )
    except Exception as exc:
        logger.error(f"[IntegrationAPI] sync works failed: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"作品数据同步失败: {exc}")

    detail = None
    for item in result.get("details") or []:
        if str(item.get("account_id") or "") == request.account_id:
            detail = item
            break

    if not detail:
        raise HTTPException(status_code=404, detail="没有找到该账号的同步结果，请确认账号状态有效")
    if not detail.get("success"):
        error_text = str(detail.get("error") or "").strip()
        if error_text.lower() not in {"no videos found", "no videos found."}:
            raise HTTPException(status_code=502, detail=error_text or "作品数据同步失败")

    works = _list_works(platform, request.account_id, request.limit)
    last_sync_at = works[0].get("collected_at") if works else now_beijing_iso()
    return Response(
        success=True,
        message="作品数据同步完成",
        data={
            "account_id": request.account_id,
            "platform": platform,
            "synced_count": _safe_int(detail.get("count")) or len(works),
            "matched_publish_jobs": _count_matched_publish_jobs(platform, request.account_id),
            "last_sync_at": last_sync_at,
            "collector_result": {
                "total": result.get("total", 0),
                "success": result.get("success", 0),
                "failed": result.get("failed", 0),
            },
        },
    )


@router.get("/works", response_model=Response[Dict[str, Any]])
async def list_account_works(
    platform: str = Query(..., description="平台名称，例如 douyin"),
    account_id: str = Query(..., description="账号ID"),
    limit: int = Query(20, ge=1, le=200),
    _: None = Depends(require_publish_api_key),
):
    platform_name = normalize_platform_name(platform)
    _find_account(account_id, platform_name)

    works = _list_works(platform_name, account_id, limit)
    return Response(
        success=True,
        data={
            "total": len(works),
            "items": [_format_work(work) for work in works],
        },
    )


@router.get("/publish-jobs/{task_id}/metrics", response_model=Response[Dict[str, Any]])
async def get_publish_job_metrics(
    task_id: str,
    _: None = Depends(require_publish_api_key),
    db=Depends(get_main_db),
):
    task = _get_publish_task(task_id, db)
    if not task:
        raise HTTPException(status_code=404, detail="发布任务不存在")

    work = _find_work_for_task(task)
    if not work:
        return Response(
            success=True,
            data={
                "task_id": task_id,
                "account_id": str(task.get("account_id") or ""),
                "platform_video_id": "",
                "title": task.get("title") or "",
                "play_count": 0,
                "like_count": 0,
                "comment_count": 0,
                "share_count": 0,
                "last_sync_at": "",
                "matched": False,
            },
        )

    formatted = _format_work(work, source_task_id=task_id)
    return Response(
        success=True,
        data={
            "task_id": task_id,
            "account_id": formatted["account_id"],
            "platform_video_id": formatted["platform_video_id"],
            "title": formatted["title"],
            "play_count": formatted["play_count"],
            "like_count": formatted["like_count"],
            "comment_count": formatted["comment_count"],
            "share_count": formatted["share_count"],
            "last_sync_at": formatted["last_sync_at"],
            "matched": True,
        },
    )


@router.get("/metrics", response_model=Response[Dict[str, Any]])
async def get_account_metrics(
    platform: str = Query(..., description="平台名称，例如 douyin"),
    account_id: str = Query(..., description="账号ID"),
    _: None = Depends(require_publish_api_key),
):
    platform_name = normalize_platform_name(platform)
    _find_account(account_id, platform_name)

    with _analytics_conn() as conn:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_works,
                COALESCE(SUM(play_count), 0) AS total_play,
                COALESCE(SUM(like_count), 0) AS total_like,
                COALESCE(SUM(comment_count), 0) AS total_comment,
                COALESCE(SUM(share_count), 0) AS total_share,
                MAX(COALESCE(collected_at, last_updated)) AS last_sync_at
            FROM video_analytics
            WHERE platform = ? AND account_id = ?
            """,
            (platform_name, account_id),
        ).fetchone()

    data = dict(row) if row else {}
    return Response(
        success=True,
        data={
            "account_id": account_id,
            "platform": platform_name,
            "total_works": _safe_int(data.get("total_works")),
            "total_play": _safe_int(data.get("total_play")),
            "total_like": _safe_int(data.get("total_like")),
            "total_comment": _safe_int(data.get("total_comment")),
            "total_share": _safe_int(data.get("total_share")),
            "last_sync_at": data.get("last_sync_at") or "",
        },
    )


@router.get("/publish-jobs/{task_id}", response_model=Response[Dict[str, Any]])
async def get_publish_job_status(
    task_id: str,
    _: None = Depends(require_publish_api_key),
    db=Depends(get_main_db),
):
    from fastapi_app.tasks.task_state_manager import task_state_manager

    state = task_state_manager.get_task_state(task_id)
    if state:
        return Response(success=True, data={"source": "redis", "task": state})

    try:
        if mysql_enabled():
            with sa_connection() as conn:
                row = conn.execute(
                    text("SELECT * FROM publish_tasks WHERE celery_task_id = :task_id OR task_id = :task_id"),
                    {"task_id": task_id},
                ).mappings().first()
                if row:
                    return Response(success=True, data={"source": "database", "task": dict(row)})
        else:
            cursor = db.cursor()
            cursor.execute(
                "SELECT * FROM publish_tasks WHERE celery_task_id = ? OR task_id = ?",
                (task_id, task_id),
            )
            row = cursor.fetchone()
            if row:
                columns = [col[0] for col in cursor.description]
                return Response(success=True, data={"source": "database", "task": dict(zip(columns, row))})
    except Exception as exc:
        logger.error(f"[IntegrationAPI] query publish job failed: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"查询任务失败: {exc}")

    raise HTTPException(status_code=404, detail="发布任务不存在")
