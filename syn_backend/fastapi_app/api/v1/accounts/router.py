"""
账号管理API路由
"""
from fastapi import APIRouter, HTTPException, status, Depends
from pydantic import BaseModel, Field
from typing import Optional, Any, Dict
import asyncio
import subprocess
import re
from datetime import datetime, timezone
import json
from pathlib import Path
from urllib.parse import quote, urlparse

from ....schemas.account import (
    AccountResponse,
    AccountListResponse,
    AccountCreate,
    AccountUpdate,
    AccountStatsResponse,
    DeepSyncResponse,
    AccountFilterRequest,
    FrontendAccountSnapshotRequest
)
from ....schemas.common import Response, StatusResponse
from .services import account_service
from ....core.logger import logger
from ....core.exceptions import NotFoundException, BadRequestException
from .tools import router as tools_router
from myUtils.cookie_manager import cookie_manager
from myUtils.cookie_persistence import atomic_write_json
from platforms.path_utils import resolve_cookie_file, resolve_video_file

_PLATFORM_PROFILE_URLS = {
    "douyin": "https://creator.douyin.com/",
    "kuaishou": "https://cp.kuaishou.com/",
    "xiaohongshu": "https://creator.xiaohongshu.com/new/home",
    "tencent": "https://channels.weixin.qq.com/platform",
    "channels": "https://channels.weixin.qq.com/platform",
    "tiktok": "https://www.tiktok.com/tiktokstudio/content",
}


router = APIRouter(tags=["账号管理"])

# 包含工具路由
router.include_router(tools_router)


class OpenAccountVideoRequest(BaseModel):
    platform: Optional[str] = Field(default=None, description="视频平台")
    video_id: Optional[str] = Field(default=None, description="平台视频ID")
    video_url: Optional[str] = Field(default=None, description="视频链接")


_ACCOUNT_VIDEO_PLATFORM_ALIASES = {"tk": "tiktok", "tencent": "channels"}
_ACCOUNT_VIDEO_DOMAINS = {
    "douyin": ("douyin.com",),
    "kuaishou": ("kuaishou.com",),
    "xiaohongshu": ("xiaohongshu.com",),
    "bilibili": ("bilibili.com",),
    "channels": ("channels.weixin.qq.com",),
    "tiktok": ("tiktok.com",),
    "instagram": ("instagram.com",),
}
_ACCOUNT_VIDEO_AUTH_COOKIES = {
    "instagram": {"sessionid"},
    "douyin": {"sessionid", "sessionid_ss", "sid_guard", "uid_tt", "uid_tt_ss"},
    "kuaishou": {
        "passtoken",
        "userid",
        "kuaishou.server.webday7_st",
        "kuaishou.web.cp.api_st",
    },
    "xiaohongshu": {
        "web_session",
        "galaxy_creator_session_id",
        "galaxy.creator.beaker.session.id",
        "customer-sso-sid",
    },
    "bilibili": {"sessdata", "dedeuserid"},
    "channels": {"sessionid", "wxuin"},
    "tiktok": {
        "sessionid",
        "sessionid_ss",
        "sid_tt",
        "sid_guard",
        "uid_tt",
        "uid_tt_ss",
        "sso_uid_tt",
        "sso_uid_tt_ss",
        "passport_auth_id",
        "passport_auth_id_ss",
    },
}
_ACCOUNT_VIDEO_MANAGE_URLS = {
    "douyin": "https://creator.douyin.com/creator-micro/content/manage",
    "kuaishou": "https://cp.kuaishou.com/article/manage/video",
    "xiaohongshu": "https://creator.xiaohongshu.com/new/note-manager",
    "channels": "https://channels.weixin.qq.com/platform/post/list",
    "tiktok": "https://www.tiktok.com/tiktokstudio/content",
}


def _normalize_account_video_platform(platform: str) -> str:
    value = str(platform or "").strip().lower()
    return _ACCOUNT_VIDEO_PLATFORM_ALIASES.get(value, value)


def _host_matches_platform(platform: str, host: str) -> bool:
    normalized_host = str(host or "").strip().lower().rstrip(".")
    return any(
        normalized_host == domain or normalized_host.endswith(f".{domain}")
        for domain in _ACCOUNT_VIDEO_DOMAINS.get(platform, ())
    )


def _is_platform_video_detail_path(platform: str, path: str) -> bool:
    normalized_path = str(path or "/").lower()
    if platform == "douyin":
        return normalized_path.startswith(("/video/", "/note/"))
    if platform == "kuaishou":
        return normalized_path.startswith((
            "/statistics/work/",
            "/statistics/article/detail/",
            "/short-video/",
            "/photo/",
            "/article/manage/video/detail/",
        ))
    if platform == "xiaohongshu":
        return normalized_path.startswith(("/explore/", "/discovery/item/", "/search_result/"))
    if platform == "bilibili":
        return normalized_path.startswith("/video/")
    if platform == "tiktok":
        return bool(re.match(r"^/@[^/]+/video/\d+", normalized_path))
    if platform == "instagram":
        return bool(re.fullmatch(r"/(?:[A-Za-z0-9_.]{1,30}/)?(?:p|reels?)/[A-Za-z0-9_-]+/?", path))
    return False


def _is_platform_manage_path(platform: str, path: str) -> bool:
    normalized_path = str(path or "/").lower().rstrip("/") or "/"
    allowed_prefixes = {
        "douyin": ("/creator-micro/content/manage",),
        "kuaishou": ("/article/manage/video",),
        "xiaohongshu": ("/new/note-manager",),
        "channels": ("/platform/post/list",),
        "tiktok": ("/tiktokstudio/content",),
    }
    return normalized_path.startswith(allowed_prefixes.get(platform, ()))


def _build_account_video_url(platform: str, account: Dict[str, Any], video_id: str, video_url: str) -> str:
    platform = _normalize_account_video_platform(platform)
    if platform not in _ACCOUNT_VIDEO_DOMAINS:
        raise BadRequestException(f"暂不支持使用账号浏览器打开该平台视频: {platform or 'unknown'}")

    candidate = str(video_url or "").strip()
    if candidate:
        parsed = urlparse(candidate)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not _host_matches_platform(platform, host):
            raise BadRequestException("视频链接与所属平台不匹配或不是安全的 HTTPS 地址")
        if _is_platform_video_detail_path(platform, parsed.path):
            return candidate

    clean_video_id = str(video_id or "").strip()
    has_safe_id = bool(re.fullmatch(r"[A-Za-z0-9_-]+", clean_video_id))
    synthetic_id = clean_video_id.startswith(("dy_dom_", "ks_dom_", "xhs_dom_", "channels_dom_", "tk_dom_"))
    if clean_video_id:
        if synthetic_id:
            manage_url = _ACCOUNT_VIDEO_MANAGE_URLS.get(platform)
            if manage_url:
                return manage_url
        if platform in {"douyin", "tiktok"} and not clean_video_id.isdigit():
            raise BadRequestException("视频ID格式无效，无法构造平台视频地址")
        if platform in {"kuaishou", "xiaohongshu"} and not has_safe_id:
            raise BadRequestException("视频ID格式无效，无法构造平台视频地址")
        if platform == "douyin":
            return f"https://www.douyin.com/video/{clean_video_id}"
        if platform == "kuaishou":
            return f"https://cp.kuaishou.com/statistics/work/{quote(clean_video_id, safe='_-')}"
        if platform == "xiaohongshu":
            return f"https://www.xiaohongshu.com/explore/{quote(clean_video_id, safe='_-')}"
        if platform == "bilibili":
            if clean_video_id.upper().startswith("BV") and has_safe_id:
                return f"https://www.bilibili.com/video/{clean_video_id}"
            if clean_video_id.isdigit():
                return f"https://www.bilibili.com/video/av{clean_video_id}"
            raise BadRequestException("B站视频ID格式无效")
        if platform == "channels":
            return _ACCOUNT_VIDEO_MANAGE_URLS["channels"]
        if platform == "tiktok":
            handle = str(account.get("user_id") or "").strip().lstrip("@")
            if not handle:
                raise BadRequestException("该账号缺少 TikTok 用户名，无法按视频ID构造视频地址")
            safe_handle = quote(handle, safe="._-")
            return f"https://www.tiktok.com/@{safe_handle}/video/{clean_video_id}"

    if candidate:
        parsed = urlparse(candidate)
        if _is_platform_manage_path(platform, parsed.path):
            return candidate
    if platform == "channels":
        return _ACCOUNT_VIDEO_MANAGE_URLS["channels"]
    raise BadRequestException("该记录缺少可用的平台视频链接或视频ID")


def _build_tiktok_video_url(account: Dict[str, Any], video_id: str, video_url: str) -> str:
    return _build_account_video_url("tiktok", account, video_id, video_url)


def _has_platform_auth_cookie(storage_state: Dict[str, Any], platform: str) -> bool:
    platform = _normalize_account_video_platform(platform)
    auth_cookie_names = _ACCOUNT_VIDEO_AUTH_COOKIES.get(platform, set())
    now_ts = datetime.now(timezone.utc).timestamp()
    for cookie in storage_state.get("cookies") or []:
        if not isinstance(cookie, dict):
            continue
        if str(cookie.get("name") or "").strip().lower() not in auth_cookie_names:
            continue
        cookie_domain = str(cookie.get("domain") or "").strip().lower().lstrip(".")
        if (
            not cookie.get("value")
            or not _host_matches_platform(platform, cookie_domain)
        ):
            continue
        try:
            expires = float(cookie.get("expires", -1) or -1)
        except (TypeError, ValueError):
            expires = -1
        if expires <= 0 or expires > now_ts:
            return True
    return False


def _has_tiktok_auth_cookie(storage_state: Dict[str, Any]) -> bool:
    return _has_platform_auth_cookie(storage_state, "tiktok")


def _safe_json_dict(value: Any) -> Dict[str, Any]:
    """Parse JSON strings from browser localStorage without breaking the request."""
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _extract_xhs_identity_from_storage_state(storage_state: Any) -> Dict[str, str]:
    """Extract Xiaohongshu redId/name from the real creator-center browser state."""
    identity = {"red_id": "", "name": "", "avatar": "", "internal_user_id": ""}
    if not isinstance(storage_state, dict):
        return identity

    top_user_info = storage_state.get("user_info")
    if isinstance(top_user_info, dict):
        identity["red_id"] = str(
            top_user_info.get("redId")
            or top_user_info.get("red_id")
            or top_user_info.get("user_id")
            or ""
        ).strip()
        identity["name"] = str(
            top_user_info.get("userName")
            or top_user_info.get("nickname")
            or top_user_info.get("name")
            or ""
        ).strip()
        identity["avatar"] = str(
            top_user_info.get("userAvatar")
            or top_user_info.get("avatar")
            or ""
        ).strip()

    for origin in storage_state.get("origins") or []:
        if "xiaohongshu.com" not in str(origin.get("origin") or ""):
            continue
        for item in origin.get("localStorage") or []:
            if item.get("name") != "USER_INFO_FOR_BIZ":
                continue
            biz_info = _safe_json_dict(item.get("value"))
            red_id = str(biz_info.get("redId") or biz_info.get("red_id") or "").strip()
            name = str(biz_info.get("userName") or biz_info.get("nickname") or "").strip()
            avatar = str(biz_info.get("userAvatar") or biz_info.get("avatar") or "").strip()
            internal_user_id = str(biz_info.get("userId") or "").strip()
            if red_id:
                identity["red_id"] = red_id
            if name:
                identity["name"] = name
            if avatar:
                identity["avatar"] = avatar
            if internal_user_id:
                identity["internal_user_id"] = internal_user_id
    return identity


@router.get("", response_model=AccountListResponse, include_in_schema=False)
@router.get("/", response_model=AccountListResponse)
async def list_accounts(
    platform: Optional[str] = None,
    status: Optional[str] = None,
    skip: int = 0,
    limit: int = 100
):
    """
    获取账号列表

    - **platform**: 平台过滤（xiaohongshu/channels/douyin/kuaishou/bilibili/tiktok）
    - **status**: 状态过滤（valid/expired/error/file_missing）
    - **skip**: 跳过数量
    - **limit**: 限制数量（最大1000）
    """
    try:
        result = await account_service.list_accounts(platform, status, skip, limit)
        return AccountListResponse(
            success=True,
            total=result["total"],
            items=result["items"]
        )
    except Exception as e:
        logger.error(f"获取账号列表失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{account_id}", response_model=Response[AccountResponse])
async def get_account(account_id: str):
    """
    获取账号详情

    - **account_id**: 账号ID
    """
    try:
        account = await account_service.get_account(account_id)
        return Response(success=True, data=account)
    except NotFoundException as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"获取账号详情失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{account_id}/creator-center/data", response_model=Response[dict])
async def get_creator_center_data(account_id: str):
    """
    获取打开创作中心所需的数据（URL 和 storage_state），供 Electron 前端自主打开。
    """
    try:
        account = cookie_manager.get_account_by_id(account_id)
        if not account:
            raise NotFoundException(f"账号不存在: {account_id}")

        platform = (account.get("platform") or "").strip().lower()
        cookie_file = account.get("cookie_file") or account.get("cookieFile")
        if not cookie_file:
            raise BadRequestException("该账号缺少 cookie_file")

        cookie_path = resolve_cookie_file(cookie_file)
        p = Path(cookie_path)
        if not p.exists():
            raise BadRequestException(f"Cookie 文件不存在: {cookie_path}")

        raw_state = json.loads(p.read_text(encoding="utf-8"))
        storage_state = raw_state
        if platform == "bilibili" and isinstance(raw_state, dict) and "cookie_info" in raw_state:
            storage_state = _build_storage_state_from_biliup_cookie(raw_state)

        url = _PLATFORM_PROFILE_URLS.get(platform)
        if not url:
            if platform == "bilibili":
                url = "https://member.bilibili.com/platform/home"
            else:
                raise BadRequestException(f"不支持的平台: {platform}")

        return Response(success=True, data={
            "url": url,
            "platform": platform,
            "storage_state": storage_state,
            "account_id": account_id,
            "user_id": account.get("user_id")
        })

    except NotFoundException as e:
        raise HTTPException(status_code=404, detail=str(e))
    except BadRequestException as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"获取创作中心数据失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{account_id}/douyin/music")
async def get_douyin_music(account_id: str, source: str = "all", limit: int = 20):
    """读取指定抖音账号在创作中心可见的背景音乐列表。"""
    account = cookie_manager.get_account_by_id(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="账号不存在")
    if str(account.get("platform") or "").lower() != "douyin":
        raise HTTPException(status_code=400, detail="仅支持抖音账号")

    cookie_file = account.get("cookie_file") or account.get("cookieFile")
    if not cookie_file:
        raise HTTPException(status_code=400, detail="该账号缺少 Cookie 文件")
    cookie_path = Path(resolve_cookie_file(cookie_file))
    if not cookie_path.is_file():
        raise HTTPException(status_code=400, detail="该账号 Cookie 文件不存在")
    try:
        storage_state = json.loads(cookie_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="该账号 Cookie 数据无法读取") from exc

    from playwright_worker.client import get_worker_client

    client = get_worker_client()
    response = await client.client.post(
        f"{client.worker_url}/douyin/music/list",
        json={"storage_state": storage_state, "account_id": account_id, "source": source, "limit": limit},
        timeout=90.0,
    )
    try:
        payload = response.json()
    except Exception:
        payload = {}
    if response.status_code >= 400 or not payload.get("success"):
        raise HTTPException(status_code=response.status_code or 500, detail=payload.get("error") or "读取抖音音乐失败")
    return Response(success=True, data=payload.get("data") or {"items": [], "total": 0})


@router.post("/{account_id}/tiktok/music")
async def get_tiktok_music(account_id: str, payload: Dict[str, Any]):
    """Read TikTok Studio photo music for the selected image context.

    TikTok's recommendation list is generated only after the current photo
    upload creates ``zip_uri`` and ``creation_id``.  The API therefore accepts
    the selected local image paths and lets the Playwright Worker build a
    temporary, non-publishing photo editor.
    """
    account = cookie_manager.get_account_by_id(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="账号不存在")
    if str(account.get("platform") or "").lower() not in {"tiktok", "tk"}:
        raise HTTPException(status_code=400, detail="仅支持 TikTok 账号")

    cookie_file = account.get("cookie_file") or account.get("cookieFile")
    if not cookie_file:
        raise HTTPException(status_code=400, detail="该账号缺少 Cookie 文件")
    cookie_path = Path(resolve_cookie_file(cookie_file))
    if not cookie_path.is_file():
        raise HTTPException(status_code=400, detail="该账号 Cookie 文件不存在")
    try:
        storage_state = json.loads(cookie_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="该账号 Cookie 数据无法读取") from exc

    raw_paths = payload.get("image_paths") or payload.get("imagePaths") or []
    if not isinstance(raw_paths, list) or not raw_paths:
        raise HTTPException(status_code=400, detail="请选择至少一张图文图片")
    image_paths = [str(resolve_video_file(path)) for path in raw_paths if str(path or "").strip()]
    if not image_paths:
        raise HTTPException(status_code=400, detail="图文图片路径无效")
    missing = [path for path in image_paths if not Path(path).is_file()]
    if missing:
        raise HTTPException(status_code=400, detail=f"图文图片文件不存在: {missing[:3]}")

    source = str(payload.get("source") or "all").strip().lower()
    limit = int(payload.get("limit") or 50)
    if source not in {"recommend", "fav", "recent", "all"}:
        raise HTTPException(status_code=400, detail="不支持的 TikTok 音乐分类")
    if limit < 1 or limit > 50:
        raise HTTPException(status_code=400, detail="音乐数量必须在 1 到 50 之间")

    from playwright_worker.client import get_worker_client

    client = get_worker_client()
    response = await client.client.post(
        f"{client.worker_url}/tiktok/music/list",
        json={
            "storage_state": storage_state,
            "account_id": account_id,
            "image_paths": image_paths,
            "source": source,
            "limit": limit,
        },
        timeout=180.0,
    )
    try:
        result = response.json()
    except Exception:
        result = {}
    if response.status_code >= 400 or not result.get("success"):
        raise HTTPException(status_code=response.status_code or 500, detail=result.get("error") or "读取 TikTok 音乐失败")
    return Response(success=True, data=result.get("data") or {"items": [], "total": 0})


def _persist_tiktok_avatar_refresh(
    account_id: str,
    cookie_path: Path,
    storage_state: Dict[str, Any],
    avatar: str,
) -> bool:
    """Persist a newly collected TikTok avatar without replacing other account fields."""
    normalized_avatar = str(avatar or "").strip()
    parsed_avatar = urlparse(normalized_avatar)
    if parsed_avatar.scheme not in {"http", "https"} or not parsed_avatar.netloc:
        raise BadRequestException("TikTok 返回的头像地址无效，未覆盖原头像")

    existing_user_info = storage_state.get("user_info")
    current_avatar = (
        str(existing_user_info.get("avatar") or "").strip()
        if isinstance(existing_user_info, dict)
        else ""
    )
    changed = current_avatar != normalized_avatar
    if not changed:
        return False

    user_info = storage_state.get("user_info")
    if not isinstance(user_info, dict):
        user_info = {}
        storage_state["user_info"] = user_info
    user_info["avatar"] = normalized_avatar

    if not cookie_manager.update_account(account_id, avatar=normalized_avatar):
        raise NotFoundException(f"账号不存在或头像更新失败: {account_id}")
    atomic_write_json(cookie_path, storage_state)
    return True


@router.post("/{account_id}/tiktok-avatar/refresh", response_model=Response[dict])
async def refresh_tiktok_avatar(account_id: str):
    """Refresh a broken TikTok avatar after a successful manual login check."""
    try:
        account = cookie_manager.get_account_by_id(account_id)
        if not account:
            raise NotFoundException(f"账号不存在: {account_id}")

        platform = (account.get("platform") or "").strip().lower()
        if platform != "tiktok":
            raise BadRequestException("仅支持刷新 TikTok 账号头像")

        cookie_file = account.get("cookie_file") or account.get("cookieFile")
        if not cookie_file:
            raise BadRequestException("该账号缺少 Cookie 文件，无法刷新头像")

        cookie_path = Path(resolve_cookie_file(cookie_file))
        if not cookie_path.is_file():
            raise BadRequestException("该账号 Cookie 文件不存在，无法刷新头像")

        try:
            storage_state = json.loads(cookie_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BadRequestException("该账号 Cookie 文件无法读取，无法刷新头像") from exc
        if not isinstance(storage_state, dict) or not isinstance(storage_state.get("cookies"), list):
            raise BadRequestException("该账号 Cookie 数据无效，无法刷新头像")

        from config.conf import PLAYWRIGHT_HEADLESS
        from playwright_worker.client import get_worker_client

        data = await get_worker_client().enrich_account(
            platform="tiktok",
            storage_state=storage_state,
            account_id=account_id,
            headless=bool(PLAYWRIGHT_HEADLESS),
        )
        avatar = str((data or {}).get("avatar") or "").strip()
        if not avatar:
            return Response(success=True, data={
                "updated": False,
                "avatar": account.get("avatar") or "",
                "reason": "TikTok 页面未返回头像，已保留原头像",
            })

        updated = _persist_tiktok_avatar_refresh(account_id, cookie_path, storage_state, avatar)
        return Response(success=True, data={
            "updated": updated,
            "avatar": avatar,
            "source": "tiktok_studio",
        })

    except NotFoundException as e:
        raise HTTPException(status_code=404, detail=str(e))
    except BadRequestException as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"刷新 TikTok 账号头像失败: {e}")
        raise HTTPException(status_code=500, detail="刷新 TikTok 账号头像失败")


@router.post("/{account_id}/creator-center/open", response_model=Response[dict])
async def open_creator_center(account_id: str):
    """
    打开该账号对应平台的创作中心（使用该账号 cookie 登录态）。

    说明：会在运行 Worker 的机器上打开浏览器窗口（需要 `scripts/launchers/start_worker.bat` 已启动）。
    """
    try:
        account = cookie_manager.get_account_by_id(account_id)
        if not account:
            raise NotFoundException(f"账号不存在: {account_id}")

        platform = (account.get("platform") or "").strip().lower()
        cookie_file = account.get("cookie_file") or account.get("cookieFile")
        if not cookie_file:
            raise BadRequestException("该账号缺少 cookie_file，无法打开创作中心")

        cookie_path = resolve_cookie_file(cookie_file)
        p = Path(cookie_path)
        if not p.exists():
            raise BadRequestException(f"Cookie 文件不存在: {cookie_path}")

        raw_state = json.loads(p.read_text(encoding="utf-8"))
        storage_state = raw_state
        if platform == "bilibili" and isinstance(raw_state, dict) and "cookie_info" in raw_state:
            storage_state = _build_storage_state_from_biliup_cookie(raw_state)
        if platform == "xiaohongshu":
            expected_user_id = str(account.get("user_id") or "").strip()
            expected_name = str(account.get("name") or account.get("original_name") or "").strip()
            identity = _extract_xhs_identity_from_storage_state(storage_state)
            actual_red_id = identity.get("red_id", "").strip()
            actual_name = identity.get("name", "").strip()
            if expected_user_id and actual_red_id and expected_user_id != actual_red_id:
                raise BadRequestException(
                    "该小红书账号的登录态与账号记录不一致："
                    f"当前选择 {expected_name or expected_user_id}（{expected_user_id}），"
                    f"Cookie 实际为 {actual_name or actual_red_id}（{actual_red_id}）。"
                    "请删除该账号后重新扫码绑定正确的小红书账号。"
                )

        from playwright_worker.client import get_worker_client
        from myUtils.account_network import resolve_account_network

        network = resolve_account_network(account_id, platform=platform)
        logger.info(
            f"[Account Creator] account={account_id} network={network.get('mode')} "
            f"proxy={(network.get('proxy') or {}).get('server') or '-'}"
        )
        client = get_worker_client()
        try:
            data = await client.open_creator_center(
                platform=platform,
                storage_state=storage_state,
                account_id=account_id,
                apply_fingerprint=True,
                headless=False,
                proxy=network.get("proxy"),
                disable_proxy=bool(network.get("disable_proxy", True)),
                verify_outbound_ip=network.get("mode") == "bound_proxy",
                expected_outbound_ip=network.get("expected_outbound_ip") or None,
                enable_fingerprint_init_script=False,
                enable_stealth_init_script=False,
            )
            return Response(success=True, data={**data, "network_mode": network.get("mode")})
        except Exception as e:
            if platform != "bilibili" or network.get("mode") == "bound_proxy":
                raise
            logger.warning(f"B站打开创作中心失败，尝试 biliup 登录: {e}")
            data = await _open_bilibili_creator_center_with_biliup(account_id, p)
            return Response(success=True, data=data)

    except NotFoundException as e:
        raise HTTPException(status_code=404, detail=str(e))
    except BadRequestException as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"打开创作中心失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{account_id}/video/open", response_model=Response[dict])
async def open_account_video(account_id: str, payload: OpenAccountVideoRequest):
    """使用所属账号的登录态、绑定代理和稳定指纹打开平台视频。"""
    try:
        account = cookie_manager.get_account_by_id(account_id)
        if not account:
            raise NotFoundException(f"账号不存在: {account_id}")

        platform = _normalize_account_video_platform(account.get("platform") or "")
        requested_platform = _normalize_account_video_platform(payload.platform or platform)
        if platform not in _ACCOUNT_VIDEO_DOMAINS:
            raise BadRequestException(f"当前平台暂不支持账号浏览器打开: {platform or 'unknown'}")
        if requested_platform != platform:
            raise BadRequestException("视频平台与所属账号平台不一致")

        cookie_file = account.get("cookie_file") or account.get("cookieFile")
        if not cookie_file:
            raise BadRequestException("该账号缺少 Cookie 文件，无法打开视频")
        cookie_path = Path(resolve_cookie_file(cookie_file))
        if not cookie_path.exists():
            raise BadRequestException(f"Cookie 文件不存在: {cookie_path}")
        try:
            raw_state = json.loads(cookie_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BadRequestException("该账号 Cookie 文件无法读取，请重新登录") from exc
        storage_state = raw_state
        if platform == "bilibili" and isinstance(raw_state, dict) and "cookie_info" in raw_state:
            storage_state = _build_storage_state_from_biliup_cookie(raw_state)
        if not isinstance(storage_state, dict) or not storage_state.get("cookies"):
            raise BadRequestException("该账号保存的 Cookie 为空，请重新登录")
        if not _has_platform_auth_cookie(storage_state, platform):
            raise BadRequestException("该账号缺少有效的平台登录 Cookie，请重新登录")

        target_url = _build_account_video_url(
            platform,
            account,
            payload.video_id or "",
            payload.video_url or "",
        )
        from fastapi_app.services.ip_pool_service import get_ip_pool_service
        from myUtils.account_network import resolve_account_network
        try:
            network = resolve_account_network(
                account_id,
                platform=platform,
                target_host=urlparse(target_url).hostname if target_url else None,
                ip_service=get_ip_pool_service(),
            )
        except RuntimeError as exc:
            raise BadRequestException(str(exc)) from exc
        proxy = network.get("proxy")
        disable_proxy = bool(network.get("disable_proxy", True))
        verify_outbound_ip = network.get("mode") == "bound_proxy"
        network_mode = network.get("mode")
        from playwright_worker.client import get_worker_client
        client = get_worker_client()
        data = await client.open_creator_center(
            platform=platform,
            storage_state=storage_state,
            account_id=account_id,
            apply_fingerprint=True,
            headless=False,
            url=target_url,
            proxy=proxy,
            disable_proxy=disable_proxy,
            enable_fingerprint_init_script=False,
            enable_stealth_init_script=False,
            verify_outbound_ip=verify_outbound_ip,
            validate_account_video=True,
        )
        return Response(success=True, data={**data, "target_url": target_url, "network_mode": network_mode})

    except NotFoundException as e:
        raise HTTPException(status_code=404, detail=str(e))
    except BadRequestException as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"使用账号登录态打开视频失败: {e}")
        worker_status = int(getattr(e, "status_code", 500) or 500)
        raise HTTPException(
            status_code=worker_status if 400 <= worker_status < 600 else 500,
            detail=str(e),
        )


@router.post("/{account_id}/sec-uid", response_model=Response[dict])
async def fetch_account_sec_uid(account_id: str):
    """
    Fetch Douyin sec_uid using creator center with stored cookies.
    """
    try:
        account = cookie_manager.get_account_by_id(account_id)
        if not account:
            raise NotFoundException(f"Account not found: {account_id}")

        platform = (account.get("platform") or "").strip().lower()
        if platform != "douyin":
            raise BadRequestException("sec_uid only supported for douyin")

        cookie_file = account.get("cookie_file") or account.get("cookieFile")
        if not cookie_file:
            raise BadRequestException("Missing cookie_file for account")

        cookie_path = resolve_cookie_file(cookie_file)
        p = Path(cookie_path)
        if not p.exists():
            raise BadRequestException(f"Cookie file not found: {cookie_path}")

        raw_state = json.loads(p.read_text(encoding="utf-8"))
        storage_state = raw_state

        from playwright_worker.client import get_worker_client
        client = get_worker_client()
        data = await client.fetch_creator_sec_uid(
            platform=platform,
            storage_state=storage_state,
            account_id=account_id,
            headless=True,
        )
        sec_uid = (data or {}).get("sec_uid")

        if sec_uid:
            if not isinstance(raw_state, dict):
                raw_state = {}
            user_info = raw_state.get("user_info")
            if not isinstance(user_info, dict):
                user_info = {}
                raw_state["user_info"] = user_info
            if user_info.get("sec_uid") != sec_uid:
                user_info["sec_uid"] = sec_uid
                p.write_text(json.dumps(raw_state, ensure_ascii=True, indent=2), encoding="utf-8")

        return Response(success=True, data={"sec_uid": sec_uid})

    except NotFoundException as e:
        raise HTTPException(status_code=404, detail=str(e))
    except BadRequestException as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Fetch sec_uid failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


def _build_storage_state_from_biliup_cookie(cookie_data: Dict[str, Any]) -> Dict[str, Any]:
    from uploader.bilibili_uploader.cookie_refresher import to_biliup_cookie_format

    normalized = to_biliup_cookie_format(cookie_data or {})
    cookies_list = (normalized.get("cookie_info") or {}).get("cookies") or []
    if not isinstance(cookies_list, list):
        cookies_list = []
    return {"cookies": cookies_list, "origins": []}


async def _open_bilibili_creator_center_with_biliup(
    account_id: str,
    cookie_path: Path,
) -> Dict[str, Any]:
    biliup_exe = Path(__file__).resolve().parents[4] / "uploader" / "bilibili_uploader" / "biliup.exe"
    if not biliup_exe.exists():
        raise BadRequestException(f"biliup.exe 不存在: {biliup_exe}")

    cookie_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [str(biliup_exe), "-u", str(cookie_path), "login"]

    # 抑制 biliup.exe 的标准输出，防止日志爆炸
    await asyncio.to_thread(
        subprocess.run,
        cmd,
        check=True,
        cwd=str(biliup_exe.parent),
        stdout=subprocess.DEVNULL,  # 抑制标准输出
        stderr=subprocess.DEVNULL,  # 抑制标准错误
    )

    cookie_data = json.loads(cookie_path.read_text(encoding="utf-8"))
    storage_state = _build_storage_state_from_biliup_cookie(cookie_data)
    if not storage_state.get("cookies"):
        raise BadRequestException("biliup 登录未获取到有效 Cookie")

    try:
        extracted = cookie_manager._extract_user_info_from_cookie("bilibili", cookie_data) or {}
        name = extracted.get("name")
        avatar = extracted.get("avatar")
        user_id = extracted.get("user_id")
        update_kwargs = {
            "status": "valid",
            "last_checked": datetime.now(timezone.utc).isoformat(),
        }
        if user_id:
            update_kwargs["user_id"] = str(user_id)
        if name:
            update_kwargs["name"] = str(name)
        if avatar:
            update_kwargs["avatar"] = str(avatar)
        cookie_manager.update_account(account_id, **update_kwargs)
    except Exception as e:
        logger.warning(f"更新 B站账号信息失败（忽略）: {e}")

    from playwright_worker.client import get_worker_client
    client = get_worker_client()
    return await client.open_creator_center(
        platform="bilibili",
        storage_state=storage_state,
        account_id=account_id,
        apply_fingerprint=True,
        headless=False,
    )


@router.post("/{account_id}/creator-center/open-biliup", response_model=Response[dict])
async def open_creator_center_biliup(account_id: str):
    """
    使用 biliup.exe 登录并打开 B站创作者中心（解决 B站账号 cookie 为空/不兼容的问题）。
    """
    try:
        account = cookie_manager.get_account_by_id(account_id)
        if not account:
            raise NotFoundException(f"账号不存在: {account_id}")

        platform = (account.get("platform") or "").strip().lower()
        if platform != "bilibili":
            raise BadRequestException("仅支持 Bilibili 账号")

        cookie_file = account.get("cookie_file") or account.get("cookieFile")
        if not cookie_file:
            raise BadRequestException("该账号缺少 cookie_file，无法打开创作中心")

        from myUtils.account_network import resolve_account_network
        network = resolve_account_network(account_id, platform=platform)
        if network.get("mode") == "bound_proxy":
            raise BadRequestException("该账号绑定了代理，biliup 兜底不支持传递账号代理，已停止以防止使用本机网络")

        cookie_path = resolve_cookie_file(cookie_file)
        p = Path(cookie_path)
        data = await _open_bilibili_creator_center_with_biliup(account_id, p)
        return Response(success=True, data=data)

    except NotFoundException as e:
        raise HTTPException(status_code=404, detail=str(e))
    except BadRequestException as e:
        raise HTTPException(status_code=400, detail=str(e))
    except subprocess.CalledProcessError as e:
        logger.error(f"biliup.exe 登录失败: {e}")
        raise HTTPException(status_code=500, detail="biliup.exe 登录失败")
    except Exception as e:
        logger.error(f"打开创作中心失败(Biliup): {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("", response_model=StatusResponse, status_code=status.HTTP_201_CREATED, include_in_schema=False)
@router.post("/", response_model=StatusResponse, status_code=status.HTTP_201_CREATED)
async def create_account(account_data: AccountCreate):
    """
    创建账号

    需要提供完整的账号信息和Cookie数据
    """
    try:
        result = await account_service.create_account(account_data.dict())
        return StatusResponse(**result)
    except BadRequestException as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"创建账号失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/{account_id}", response_model=StatusResponse)
async def update_account(account_id: str, update_data: AccountUpdate):
    """
    更新账号信息

    - **account_id**: 账号ID
    - 可更新字段: name, note, status, avatar, original_name
    """
    try:
        # 只包含非None的字段
        data = update_data.dict(exclude_unset=True)
        result = await account_service.update_account(account_id, data)
        return StatusResponse(**result)
    except NotFoundException as e:
        raise HTTPException(status_code=404, detail=str(e))
    except BadRequestException as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"更新账号失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/invalid", response_model=StatusResponse)
async def delete_invalid_accounts():
    """
    删除所有异常账号

    - 删除账号状态不为 'valid' 的账号
    - 删除登录状态为掉线或检测失败的账号
    - 同时删除对应的 Cookie 文件
    """
    try:
        result = await account_service.delete_invalid_accounts()
        return StatusResponse(**result)
    except Exception as e:
        logger.error(f"删除失效账号失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{account_id}", response_model=StatusResponse)
async def delete_account(account_id: str):
    """
    删除账号

    - **account_id**: 账号ID
    - 会同时删除Cookie文件
    """
    try:
        result = await account_service.delete_account(account_id)
        return StatusResponse(**result)
    except NotFoundException as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"删除账号失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))





# DISABLED: deep-sync 会导致账号数据混乱，已禁用
# @router.post("/deep-sync", response_model=DeepSyncResponse)
# async def deep_sync_accounts():
#     """
#     深度同步账号
#
#     - 备份现有Cookie文件
#     - 扫描磁盘文件，添加未入库的账号
#     - 标记文件丢失的账号
#     - 清理超过7天的备份
#     """
#     try:
#         result = await account_service.deep_sync()
#         return DeepSyncResponse(**result)
#     except Exception as e:
#         logger.error(f"深度同步失败: {e}")
#         raise HTTPException(status_code=500, detail=str(e))


@router.get("/stats/summary", response_model=Response[AccountStatsResponse])
async def get_account_stats():
    """
    获取账号统计信息

    - 总数、各状态数量
    - 按平台分组统计
    """
    try:
        stats = await account_service.get_stats()
        return Response(success=True, data=stats)
    except Exception as e:
        logger.error(f"获取统计失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/filter", response_model=AccountListResponse)
async def filter_accounts(filter_req: AccountFilterRequest):
    """
    高级筛选账号

    - 支持多条件组合筛选
    - 支持分页
    """
    try:
        result = await account_service.list_accounts(
            platform=filter_req.platform,
            status=filter_req.status,
            skip=filter_req.skip,
            limit=filter_req.limit
        )
        return AccountListResponse(
            success=True,
            total=result["total"],
            items=result["items"]
        )
    except Exception as e:
        logger.error(f"筛选账号失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/prune-by-frontend", response_model=Response[dict])
async def prune_by_frontend_snapshot(request: FrontendAccountSnapshotRequest):
    """
    Persist the frontend account snapshot without deleting backend data.

    The account page can submit a partial list while its initial request is
    still loading.  Treating that transient list as authoritative deletes
    valid accounts and their Cookie files during startup or refresh.  Account
    deletion remains available through the explicit DELETE account endpoint.
    """
    try:
        snapshot = [{"account_id": acc.account_id, "platform": acc.platform, "user_id": acc.user_id} for acc in request.accounts]
        result = cookie_manager.save_frontend_snapshot(snapshot)
        result.update({"removed": 0, "skipped": 1, "protected": True})
        return Response(success=True, data=result)
    except Exception as e:
        logger.error(f"Prune by frontend failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# DISABLED: sync-user-info 功能暂时关闭（等待优化）
# @router.post("/sync-user-info", response_model=Response[dict])
# async def sync_user_info():
#     """
#     同步所有账号的用户信息
#
#     - 通过访问平台页面抓取最新的用户名、头像、ID
#     - 更新cookie文件和数据库
#     - 支持平台: 快手、抖音、视频号、小红书、B站
#     """
#     try:
#         result = await account_service.sync_user_info()
#         return Response(success=True, data=result)
#     except Exception as e:
#         logger.error(f"同步用户信息失败: {e}")
#         raise HTTPException(status_code=500, detail=str(e))
