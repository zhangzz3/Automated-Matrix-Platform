from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from fastapi_app.api.v1.account_warmup.router import _build_warmup_launch_kwargs
from fastapi_app.core import logger
from fastapi_app.models.ip_pool import IPProtocol
from fastapi_app.schemas.common import Response
from fastapi_app.services.douyin_comment_lifecycle_browser import delete_douyin_comment_from_page
from fastapi_app.services.douyin_comment_lifecycle_service import douyin_comment_lifecycle_service
from fastapi_app.services.ip_pool_service import get_ip_pool_service
from myUtils.cookie_manager import cookie_manager
from myUtils.playwright_context_factory import create_context_with_policy
from platforms.path_utils import resolve_cookie_file
from utils.playwright_provider import async_playwright


router = APIRouter(prefix="/douyin-outbound-comments", tags=["抖音出站评论"])


class DeleteOutboundCommentRequest(BaseModel):
    confirm: bool = Field(False, description="必须明确确认后才执行单条删除")


def _resolve_delete_account(record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    candidates: list[tuple[str, str]] = []
    for key in ("account_id", "account_unique_id", "account_uid"):
        value = str(record.get(key) or "").strip()
        if not value:
            continue
        candidates.append((key, value))

    seen_values: set[str] = set()
    for source, value in candidates:
        if value in seen_values:
            continue
        seen_values.add(value)
        if source == "account_id":
            account = cookie_manager.get_account_by_id(value)
        else:
            account = cookie_manager.get_account_by_user_id(value, platform="douyin")
        if account:
            resolved = dict(account)
            resolved["_resolved_via"] = source
            resolved["_resolved_value"] = value
            return resolved
    return None


def _extract_douyin_identity(storage_state: Any) -> Dict[str, str]:
    identity = {"uid": "", "sec_uid": "", "unique_id": ""}
    stack = [storage_state]
    while stack:
        current = stack.pop()
        if isinstance(current, str) and current.lstrip().startswith(("{", "[")):
            try:
                stack.append(json.loads(current))
            except json.JSONDecodeError:
                pass
            continue
        if isinstance(current, list):
            stack.extend(current)
            continue
        if not isinstance(current, dict):
            continue
        if current.get("unique_id") or current.get("sec_uid"):
            identity["uid"] = identity["uid"] or str(current.get("uid") or "").strip()
            identity["sec_uid"] = identity["sec_uid"] or str(current.get("sec_uid") or "").strip()
            identity["unique_id"] = identity["unique_id"] or str(current.get("unique_id") or "").strip()
        stack.extend(current.values())
    return identity


def _validate_delete_identity(record: Dict[str, Any], storage_state: Any) -> None:
    actual = _extract_douyin_identity(storage_state)
    comparisons = (
        ("account_uid", "uid", "UID"),
        ("account_sec_uid", "sec_uid", "sec_uid"),
        ("account_unique_id", "unique_id", "抖音号"),
    )
    for record_key, actual_key, label in comparisons:
        expected = str(record.get(record_key) or "").strip()
        current = str(actual.get(actual_key) or "").strip()
        if expected and current and expected != current:
            raise ValueError(f"评论记录与当前 Cookie {label} 不一致，已停止删除")


@router.get("", response_model=Response[Dict[str, Any]])
@router.get("/comments", response_model=Response[Dict[str, Any]])
async def list_outbound_comments(
    account_id: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=500),
):
    return Response(
        success=True,
        data=douyin_comment_lifecycle_service.list_comments(
            account_id=account_id,
            status=status,
            limit=limit,
        ),
    )


@router.post("/{comment_id}/delete", response_model=Response[Dict[str, Any]])
async def delete_outbound_comment(comment_id: int, request: DeleteOutboundCommentRequest):
    if not request.confirm:
        raise HTTPException(status_code=400, detail="删除评论必须明确确认")

    record = douyin_comment_lifecycle_service.get_comment_by_id(comment_id)
    if not record:
        raise HTTPException(status_code=404, detail="出站评论记录不存在")
    if record.get("status") == "deleted":
        return Response(success=True, message="该评论已经删除", data=record)
    if record.get("status") == "deleting":
        raise HTTPException(status_code=409, detail="该评论正在删除，请勿重复操作")

    record_account_id = str(record.get("account_id") or "").strip()
    account = _resolve_delete_account(record)
    if not account:
        douyin_comment_lifecycle_service.mark_delete_failed(comment_id, "绑定账号不存在")
        raise HTTPException(status_code=400, detail="评论所属账号不存在")
    if str(account.get("platform") or "").strip().lower() != "douyin":
        douyin_comment_lifecycle_service.mark_delete_failed(comment_id, "评论所属账号不是抖音账号")
        raise HTTPException(status_code=400, detail="该记录不属于抖音账号")

    record_unique_id = str(record.get("account_unique_id") or "").strip()
    account_unique_id = str(account.get("user_id") or account.get("unique_id") or "").strip()
    if record_unique_id and account_unique_id and record_unique_id != account_unique_id:
        message = "评论记录与当前账号身份不一致，已停止删除"
        douyin_comment_lifecycle_service.mark_delete_failed(comment_id, message)
        raise HTTPException(status_code=409, detail=message)

    resolved_account_id = str(account.get("account_id") or record_account_id).strip()
    cookie_file = account.get("cookie_file") or account.get("cookieFile")
    if not cookie_file:
        douyin_comment_lifecycle_service.mark_delete_failed(comment_id, "账号缺少 Cookie 文件")
        raise HTTPException(status_code=400, detail="账号缺少 Cookie 文件，请重新登录")
    cookie_path = Path(resolve_cookie_file(cookie_file))
    if not cookie_path.exists():
        douyin_comment_lifecycle_service.mark_delete_failed(comment_id, "Cookie 文件不存在")
        raise HTTPException(status_code=400, detail="账号 Cookie 文件不存在，请重新登录")
    try:
        storage_state = json.loads(cookie_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        douyin_comment_lifecycle_service.mark_delete_failed(comment_id, f"Cookie 文件无法读取: {exc}")
        raise HTTPException(status_code=400, detail="账号 Cookie 文件无法读取，请重新登录") from exc
    try:
        _validate_delete_identity(record, storage_state)
    except ValueError as exc:
        message = str(exc)
        douyin_comment_lifecycle_service.mark_delete_failed(comment_id, message)
        raise HTTPException(status_code=409, detail=message) from exc

    deleting_record = douyin_comment_lifecycle_service.mark_deleting(comment_id)
    if not deleting_record or deleting_record.get("status") != "deleting":
        raise HTTPException(status_code=409, detail="评论状态已变化，请刷新后重试")

    browser = None
    context = None
    playwright = None
    try:
        deleting_record["_account_name"] = str(
            account.get("name") or account.get("original_name") or ""
        ).strip()
        playwright = await async_playwright().start()
        launch_kwargs = _build_warmup_launch_kwargs()
        disable_proxy = True
        ip_service = get_ip_pool_service()
        bound_ip = ip_service.get_ip_for_account(resolved_account_id)
        if bound_ip:
            protocol = str(getattr(bound_ip.protocol, "value", bound_ip.protocol)).strip().lower()
            if protocol != IPProtocol.DIRECT.value:
                status_value = str(getattr(bound_ip.status, "value", bound_ip.status)).strip().lower()
                if status_value not in {"available", "in_use"}:
                    raise RuntimeError(f"账号绑定代理状态为 {status_value}，已停止删除")
                proxy = ip_service.get_playwright_proxy_config(
                    bound_ip,
                    target_host="www.douyin.com",
                    target_port=443,
                )
                if not isinstance(proxy, dict) or not str(proxy.get("server") or "").strip():
                    raise RuntimeError("账号绑定代理配置不完整，已停止删除")
                launch_kwargs["proxy"] = proxy
                disable_proxy = False

        browser, context, _, _ = await create_context_with_policy(
            playwright,
            platform="douyin",
            account_id=resolved_account_id,
            headless=False,
            storage_state=storage_state,
            force_ephemeral=True,
            launch_kwargs=launch_kwargs,
            disable_proxy=disable_proxy,
            ignore_policy_proxy=True,
            # Patchright's init-script transport can make direct Douyin
            # navigation fail with ERR_NAME_NOT_RESOLVED. Keep the same
            # account fingerprint context options, but do not inject scripts.
            enable_fingerprint_init_script=False,
            enable_stealth_init_script=False,
            require_fingerprint=True,
        )
        page = await context.new_page()
        deleting_record["_cookie_data"] = storage_state
        result = await delete_douyin_comment_from_page(page, deleting_record)
        updated = douyin_comment_lifecycle_service.mark_deleted(comment_id)
        return Response(success=True, message="抖音评论已删除", data={"result": result, "record": updated})
    except Exception as exc:
        error = str(exc)[:2000]
        updated = douyin_comment_lifecycle_service.mark_delete_failed(comment_id, error)
        logger.warning(
            f"[DouyinOutboundComment] delete failed account_id={resolved_account_id} "
            f"cid={record.get('cid')} error={error}"
        )
        raise HTTPException(status_code=502, detail=error) from exc
    finally:
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:
                pass
