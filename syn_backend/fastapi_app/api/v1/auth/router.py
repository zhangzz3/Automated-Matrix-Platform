"""
鐧诲綍璁よ瘉璺敱
鎻愪緵鍚勫钩鍙扮殑鐧诲綍API
"""
import asyncio
import uuid
import json
from pathlib import Path

from myUtils.cookie_persistence import atomic_write_json
from typing import Dict, Optional, Tuple
from fastapi import APIRouter, HTTPException, Query, Body
from fastapi_app.core.config import settings
from fastapi.responses import StreamingResponse
import time
from queue import Queue as ThreadQueue
from loguru import logger
import sqlite3
from typing import Any
from datetime import datetime, timezone

from .schemas import (
    PlatformType,
    LoginMethod,
    QRCodeResponse,
    LoginStatusResponse,
    LoginRequest,
    VerificationCodeRequest,
    LoginResult,
    CookieInfo
)






router = APIRouter(prefix="/auth", tags=["鐧诲綍璁よ瘉"])


# 鍏ㄥ眬浼氳瘽瀛樺偍
login_sessions: Dict[str, dict] = {}


def _login_platform_key(platform: PlatformType | str) -> str:
    """Map login aliases to the account/IP-pool platform keys."""
    value = getattr(platform, "value", platform)
    normalized = str(value or "").strip().lower()
    return "channels" if normalized == "tencent" else normalized


LOCAL_DIRECT_LOGIN_PROXY = "__local_direct__"


async def _prepare_login_proxy(ip_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Validate a user-selected proxy before any login browser is opened."""
    selected_id = str(ip_id or "").strip()
    if selected_id == LOCAL_DIRECT_LOGIN_PROXY:
        logger.info("[Login] Local direct connection selected for login test; no IP binding will be created")
        return None
    if not selected_id:
        return None

    from fastapi_app.models.ip_pool import IPProtocol, IPStatus
    from fastapi_app.services.ip_pool_service import get_ip_pool_service

    service = get_ip_pool_service()
    ip = service.get_ip(selected_id)
    if not ip:
        raise ValueError("所选登录代理不存在，请刷新后重试")

    protocol = str(getattr(ip.protocol, "value", ip.protocol) or "").lower()
    status = str(getattr(ip.status, "value", ip.status) or "").lower()
    if protocol == IPProtocol.DIRECT.value:
        raise ValueError("登录代理必须选择可用代理节点，不能选择本机直连")
    if status not in {IPStatus.AVAILABLE.value, IPStatus.IN_USE.value}:
        raise ValueError(f"所选登录代理当前状态为“{status}”，请先检测或更换代理")
    if len(ip.bound_account_ids) >= ip.max_bindings:
        raise ValueError(f"所选登录代理已达到绑定上限（{ip.max_bindings}）")

    healthy = await service.check_ip_health(ip)
    service.update_ip_status(ip.id, IPStatus.AVAILABLE if healthy else IPStatus.FAILED)
    if not healthy:
        raise ValueError("所选登录代理检测失败，未启动登录浏览器")

    proxy = service.get_playwright_proxy_config(ip)
    if not proxy or not str(proxy.get("server") or "").strip():
        raise ValueError("所选登录代理配置不完整")
    return {"id": ip.id, "proxy": proxy}


def _resolve_persisted_account_id(session: Dict[str, Any], user_info: Dict[str, Any]) -> str:
    """Find the final account id because duplicate-login handling may reuse one."""
    requested_id = str(session.get("account_id") or "").strip()
    user_id = str((user_info or {}).get("user_id") or "").strip()
    platform = _login_platform_key(session.get("platform"))
    try:
        from myUtils.cookie_manager import cookie_manager

        for account in cookie_manager.list_flat_accounts():
            if (
                str(account.get("platform") or "").strip().lower() == platform
                and user_id
                and str(account.get("user_id") or "").strip() == user_id
            ):
                return str(account.get("account_id") or account.get("id") or requested_id).strip()
        if cookie_manager.get_account_by_id(requested_id):
            return requested_id
    except Exception as exc:
        logger.warning(f"[Login] Resolve persisted account for proxy binding failed: {exc}")
    return requested_id


def _bind_login_proxy_after_success(session: Dict[str, Any], user_info: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """Bind the selected proxy only after the platform login has been persisted."""
    ip_id = str(session.get("login_ip_id") or "").strip()
    if not ip_id:
        return None

    account_id = _resolve_persisted_account_id(session, user_info)
    if not account_id:
        raise ValueError("登录成功但未找到已保存的账号，未绑定代理")

    from fastapi_app.services.ip_pool_service import get_ip_pool_service

    service = get_ip_pool_service()
    bound = service.bind_account_to_ip(ip_id, account_id)
    if bound is False:
        raise ValueError("IP资源池未接受账号绑定")

    # Do not report a successful binding until the in-memory record reflects it.
    # This also catches service implementations that return a truthy value but
    # fail to attach the requested account ID.
    bound_ip = service.get_ip(ip_id)
    bound_account_ids = getattr(bound_ip, "bound_account_ids", None) if bound_ip else None
    if bound_ip is None or account_id not in (bound_account_ids or []):
        raise ValueError("IP资源池绑定结果校验失败")
    service.record_usage(ip_id, success=True)
    logger.info(f"[Login] Bound selected proxy to account: account={account_id} ip_id={ip_id}")
    return {"ip_id": ip_id, "account_id": account_id}


def _safe_json_dict(value: Any) -> Dict[str, Any]:
    """Parse JSON-like values from storage_state/localStorage."""
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _extract_xhs_identity_from_cookie_data(cookie_data: Any) -> Dict[str, str]:
    """Read the real Xiaohongshu creator identity from a Playwright storage state."""
    identity = {"red_id": "", "name": "", "avatar": "", "internal_user_id": ""}
    if not isinstance(cookie_data, dict):
        return identity

    top_user_info = cookie_data.get("user_info")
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

    for origin in cookie_data.get("origins") or []:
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


def _fill_user_info_from_cookie(platform: str, cookie_data: dict, user_info: dict) -> dict:
    """Backfill user fields from cookie data when available."""
    try:
        from myUtils.cookie_manager import cookie_manager
        extracted = cookie_manager._extract_user_info_from_cookie(platform, cookie_data) or {}
        if extracted.get("user_id") and not user_info.get("user_id"):
            user_info["user_id"] = extracted["user_id"]
        if extracted.get("name") and (not user_info.get("name") or user_info.get("name") == "-"):
            user_info["name"] = extracted["name"]
        if extracted.get("avatar") and not user_info.get("avatar"):
            user_info["avatar"] = extracted["avatar"]
    except Exception as e:
        logger.warning(f"[Login] fill_user_info_from_cookie failed: {e}")
    return user_info


def _lookup_name_by_user_id(user_id: str, platform: str) -> Optional[str]:
    """Look up an existing account name by platform and user_id."""
    try:
        db_path = Path(settings.COOKIE_DB_PATH)
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                "SELECT name FROM cookie_accounts WHERE platform = ? AND user_id = ?",
                (platform, user_id)
            )
            row = cur.fetchone()
            if row and row["name"]:
                return row["name"]
    except Exception as e:
        logger.warning(f"_lookup_name_by_user_id failed: {e}")
    return None


def _choose_name(user_info: Dict[str, Any], platform: str, account_id: str) -> str:
    """Choose the best persisted display name for the account."""
    name_fields = ["name", "username", "finder_username", "finderUsername", "finderId", "user_id"]
    for field in name_fields:
        val = user_info.get(field)
        if val:
            return str(val)
    if user_info.get("user_id"):
        return str(user_info["user_id"])
    existing = _lookup_name_by_user_id(user_info.get("user_id", ""), platform) if user_info.get("user_id") else None
    if existing:
        return existing
    return account_id


def _prefer_tiktok_interface_identity(user_info: Dict[str, Any]) -> Dict[str, Any]:
    """Promote the TikTok post-list API nickname before account persistence."""
    if not isinstance(user_info, dict):
        return user_info
    extra = user_info.get("extra")
    if not isinstance(extra, dict):
        return user_info
    nickname = str(extra.get("nickname") or "").strip()
    unique_id = str(extra.get("unique_id") or "").strip()
    visible_username = nickname or unique_id
    if visible_username:
        user_info["user_id"] = visible_username
        user_info["name"] = visible_username
        user_info["username"] = unique_id or nickname
    return user_info


def _merge_from_cookie_file(account_details: Dict[str, Any], file_path: Path, platform: str):
    """Populate account fields from the cookie JSON file when possible."""
    try:
        from myUtils.cookie_manager import cookie_manager as _cm
        data = json.load(open(file_path, "r", encoding="utf-8"))
        extracted = _cm._extract_user_info_from_cookie(platform, data)
        if extracted.get("user_id") and not account_details.get("user_id"):
            account_details["user_id"] = extracted["user_id"]
        if extracted.get("avatar") and not account_details.get("avatar"):
            account_details["avatar"] = extracted["avatar"]
        if extracted.get("name") and (not account_details.get("name") or account_details.get("name") == "-"):
            account_details["name"] = extracted["name"]
    except Exception as e:
        logger.warning(f"[Login] merge_from_cookie_file failed for {file_path}: {e}")


def _normalize_cookie_list(cookies: Any) -> list:
    """Normalize cookies payload into a list of {name, value} dicts."""
    if isinstance(cookies, list):
        return cookies
    if isinstance(cookies, dict):
        return [{"name": name, "value": value} for name, value in cookies.items()]
    return []


def _placeholder_identity_reason(value: Any, account_id: str = "") -> Optional[str]:
    """Return a reason when a user identity is only a local/session placeholder."""
    text = str(value or "").strip()
    if not text:
        return "missing user_id"
    lowered = text.lower()
    if lowered in {"-", "null", "none", "unknown", "undefined", "未检测", "未登录"}:
        return f"placeholder user_id: {text}"
    if account_id and text == str(account_id).strip():
        return "user_id equals temporary account_id"
    if lowered.startswith(("account_", "pending_", "unnamed_account", "temp_")):
        return f"temporary user_id: {text}"
    try:
        uuid.UUID(text)
        return "user_id is a session uuid"
    except Exception:
        return None


def _reject_invalid_login_identity(platform_name: str, account_id: str, account_details: Dict[str, Any]) -> None:
    """Require a real platform identity before writing an account row."""
    reason = _placeholder_identity_reason(account_details.get("user_id"), account_id)
    if reason:
        name = str(account_details.get("name") or "").strip()
        logger.warning(
            f"[Login] Refuse to persist unconfirmed account: platform={platform_name} "
            f"account={account_id} name={name!r} reason={reason}"
        )
        raise ValueError(f"{platform_name} 登录未完成，未获取到真实账号ID，已取消保存")


def _reject_identity_conflict(platform_name: str, account_id: str, user_id: str) -> None:
    """Prevent a QR login from overwriting a different local account."""
    if not user_id:
        return
    try:
        db_path = Path(settings.COOKIE_DB_PATH)
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            current = conn.execute(
                "SELECT user_id FROM cookie_accounts WHERE platform = ? AND account_id = ?",
                (platform_name, account_id),
            ).fetchone()
            if current and current["user_id"] and current["user_id"] != user_id:
                raise ValueError(
                    f"{platform_name} 扫码账号与当前账号不一致，已取消保存："
                    f"当前={current['user_id']}，扫码={user_id}"
                )
            duplicate = conn.execute(
                "SELECT account_id, name FROM cookie_accounts "
                "WHERE platform = ? AND user_id = ? AND account_id != ?",
                (platform_name, user_id, account_id),
            ).fetchone()
            if duplicate:
                raise ValueError(
                    f"{platform_name} 账号已绑定到本地账号 {duplicate['account_id']}，"
                    "请先使用原账号或手动解绑后再绑定"
                )
    except ValueError:
        raise
    except Exception as e:
        logger.warning(f"[Login] Identity conflict check failed: {e}")


def _ensure_account_persisted(platform_name: str, account_id: str, account_details: Dict[str, Any], cookie_file: Path):
    """Ensure login account is persisted to cookie_store.db even if cookie_manager fails."""
    try:
        from myUtils.cookie_manager import cookie_manager
        if cookie_manager.get_account_by_id(account_id):
            return
        user_id = account_details.get("user_id")
        reason = _placeholder_identity_reason(user_id, account_id)
        if reason:
            logger.warning(
                f"[Login] Skip fallback DB insert for unconfirmed account: platform={platform_name} "
                f"account={account_id} reason={reason}"
            )
            return
        if user_id:
            try:
                with sqlite3.connect(cookie_manager.db_path) as conn:
                    conn.row_factory = sqlite3.Row
                    row = conn.execute(
                        "SELECT account_id FROM cookie_accounts WHERE platform = ? AND user_id = ?",
                        (platform_name, user_id),
                    ).fetchone()
                    if row:
                        name = account_details.get("name") or user_id
                        status = account_details.get("status") or "valid"
                        last_checked = account_details.get("last_checked") or datetime.now(timezone.utc).isoformat()
                        avatar = account_details.get("avatar")
                        original_name = account_details.get("original_name")
                        note = account_details.get("note") or "-"
                        conn.execute(
                            """
                            UPDATE cookie_accounts
                            SET name = ?, status = ?, cookie_file = ?, last_checked = ?, avatar = ?, original_name = ?, note = ?, user_id = ?
                            WHERE account_id = ?
                            """,
                            (
                                name,
                                status,
                                cookie_file.name,
                                last_checked,
                                avatar,
                                original_name,
                                note,
                                user_id,
                                row["account_id"],
                            ),
                        )
                        conn.commit()
                        logger.info(f"[Login] Fallback DB update ok: {platform_name} {row['account_id']}")
                        return
            except Exception:
                pass
        platform_code = cookie_manager._resolve_platform(platform_name)
        name = account_details.get("name") or account_details.get("user_id") or account_id
        status = account_details.get("status") or "valid"
        last_checked = account_details.get("last_checked") or datetime.now(timezone.utc).isoformat()
        avatar = account_details.get("avatar")
        original_name = account_details.get("original_name")
        note = account_details.get("note") or "-"

        with sqlite3.connect(cookie_manager.db_path) as conn:
            conn.execute(
                """
                INSERT INTO cookie_accounts (
                    account_id, platform, platform_code, name, status, cookie_file,
                    last_checked, avatar, original_name, note, user_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    platform=excluded.platform,
                    platform_code=excluded.platform_code,
                    name=excluded.name,
                    status=excluded.status,
                    cookie_file=excluded.cookie_file,
                    last_checked=excluded.last_checked,
                    avatar=excluded.avatar,
                    original_name=excluded.original_name,
                    note=excluded.note,
                    user_id=excluded.user_id
                """,
                (
                    account_id,
                    platform_name,
                    platform_code,
                    name,
                    status,
                    cookie_file.name,
                    last_checked,
                    avatar,
                    original_name,
                    note,
                    user_id,
                ),
            )
            conn.commit()
            logger.info(f"[Login] Fallback DB insert ok: {platform_name} {account_id}")
    except Exception as e:
        logger.warning(f"[Login] Fallback DB insert failed: {e}")


@router.post("/qrcode/generate", response_model=QRCodeResponse, summary="Generate login QR code")
async def generate_qrcode(
    platform: PlatformType = Query(..., description="骞冲彴绫诲瀷"),
    account_id: str = Query(..., description="璐﹀彿ID"),
    note: str = Query(default="", max_length=500, description="璐﹀彿澶囨敞"),
    ip_id: Optional[str] = Query(default=None, description="登录时使用并在成功后绑定的代理IP ID"),
):
    """
    鐢熸垚鐧诲綍浜岀淮鐮?
    鎵€鏈夊钩鍙板潎閫氳繃姝ゆ帴鍙ｇ敓鎴愪簩缁寸爜銆?

    **NEW**: 浣跨敤 Playwright Worker 鐙珛杩涚▼澶勭悊锛岃В鍐充簨浠跺惊鐜啿绐?
    """
    if platform == PlatformType.INSTAGRAM:
        account_id = str(uuid.uuid4())

    try:
        logger.info(f"[Login] QR generation started: platform={platform.value} account={account_id}")
        _prune_completed_login_sessions()

        # 浣跨敤 Playwright Worker 瀹㈡埛绔?
        from playwright_worker.client import get_worker_client
        worker = get_worker_client()
        worker_health = None
        try:
            worker_health = await worker.health_info()
        except Exception as _e:
            worker_health = {"status": "unreachable", "error": str(_e) or type(_e).__name__}

        # 登录前先验证用户选择的代理；失败时不创建浏览器会话，避免回退到本机网络。
        login_proxy = await _prepare_login_proxy(ip_id)

        # 璋冪敤 Worker 鐢熸垚浜岀淮鐮?
        from config.conf import PLAYWRIGHT_HEADLESS
        result = await worker.generate_qrcode(
            platform=platform.value.lower(),
            account_id=account_id,
            headless=bool(PLAYWRIGHT_HEADLESS),
            proxy=login_proxy["proxy"] if login_proxy else None,
        )

        session_id = result["session_id"]

        # 瀛樺偍浼氳瘽淇℃伅锛堢敤浜庡悗缁繚瀛橈級
        login_sessions[session_id] = {
            "platform": platform,
            "account_id": account_id,
            "note": note.strip(),
            "login_ip_id": login_proxy["id"] if login_proxy else "",
            "worker_session_id": session_id,  # Worker 鐨?session ID
            "status": "waiting",
            "created_at": time.time()
        }

        logger.info(f"[Login] QR generated successfully via Worker: platform={platform.value} session={session_id[:8]}")

        return QRCodeResponse(
            success=True,
            message="Instagram 登录窗口已打开" if platform == PlatformType.INSTAGRAM else f"{platform.value} QR code generated",
            qr_id=session_id,
            qr_image=result["qr_image"],
            expires_in=result.get("expires_in", 300)
        )
    except Exception as e:
        import traceback
        err = str(e) or type(e).__name__
        if isinstance(e, NotImplementedError):
            err = f"{type(e).__name__} (message empty) -> 璇锋鏌?Playwright Worker 鎺у埗鍙版棩蹇椾笌 /health 鐨?event_loop_policy"
        logger.error(
            f"[Login] QR generation failed: platform={platform.value} account={account_id} error={type(e).__name__}: {err}"
        )
        logger.debug(traceback.format_exc())
        detail = {"error": f"{type(e).__name__}: {err}"}
        try:
            if "worker_health" in locals():
                detail["worker"] = worker_health
        except Exception:
            pass
        raise HTTPException(status_code=500, detail=detail)


LOGIN_RESULT_TTL_SECONDS = 600
LOGIN_POLL_TIMEOUT_SECONDS = 120


def _prune_completed_login_sessions() -> None:
    now = time.time()
    for key, session in list(login_sessions.items()):
        finished = session.get("finished_at")
        if finished is not None and now - finished > LOGIN_RESULT_TTL_SECONDS:
            login_sessions.pop(key, None)


async def _run_login_poll(session_id: str, session: dict) -> LoginStatusResponse:
    """Keep one poll/save operation alive even after its HTTP request returns."""
    try:
        response = await asyncio.wait_for(
            _poll_and_persist_login(session_id, session), timeout=LOGIN_POLL_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        saving = session.get("status") == "saving"
        response = LoginStatusResponse(
            success=False, status="failed",
            message=("账号保存超时，请先检查账号列表，勿重复登录" if saving else "登录状态查询超时，请检查登录浏览器和本地服务"),
        )
    except HTTPException:
        # Transport failures remain retriable; do not cache them as completed logins.
        raise
    except Exception:
        logger.exception("[Login] Unexpected login poll failure")
        response = LoginStatusResponse(success=False, status="failed", message="登录处理失败，请检查服务日志")

    session["status"] = response.status
    session["message"] = response.message
    if response.status in {"confirmed", "failed", "expired"}:
        session["response"] = response
        session["finished_at"] = time.time()
    return response


@router.get("/qrcode/poll", response_model=LoginStatusResponse, summary="Poll login status")
async def poll_login_status(session_id: str = Query(..., description="登录会话ID")):
    _prune_completed_login_sessions()
    session = login_sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="登录会话不存在或已过期")
    if session.get("response") is not None:
        return session["response"]

    # Concurrent callers share the same task. A confirmed Worker session is
    # consumed only once, and persistence cannot be duplicated by another poll.
    task = session.get("poll_task")
    if task is None:
        task = asyncio.create_task(_run_login_poll(session_id, session))
        session["poll_task"] = task
        # Retrieve background exceptions even if the user closes the dialog.
        task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
    done, _ = await asyncio.wait({task}, timeout=0.1)
    if task in done:
        if session.get("poll_task") is task:
            session.pop("poll_task", None)
        return task.result()
    return LoginStatusResponse(
        success=True,
        status=session.get("status", "waiting"),
        message=session.get("message", "正在检测登录状态"),
    )


async def _poll_and_persist_login(session_id: str, session: dict):
    """
    杞鐧诲綍鐘舵€?

    **NEW**: 閫氳繃 Playwright Worker 杞鐘舵€?
    """
    platform = session["platform"]
    worker_session_id = session.get("worker_session_id", session_id)

    try:
        # 浣跨敤 Playwright Worker 瀹㈡埛绔疆璇?
        from playwright_worker.client import get_worker_client
        worker = get_worker_client()

        result = await worker.poll_status(worker_session_id)
        status = result["status"]
        session["status"] = "saving" if status == "confirmed" else status
        session["message"] = (
            "登录已确认，正在保存账号，请稍候..." if status == "confirmed" else result.get("message", "")
        )

        if status == "confirmed":
            # Publish the real phase before identity enrichment / persistence.
            await asyncio.sleep(0)
            logger.info(f"[Login] Login confirmed via Worker: platform={platform.value} session={session_id[:8]}")

            # 鏋勯€犳暟鎹粨鏋勪互鍏煎鍘熶繚瀛橀€昏緫
            data = {
                "cookies": result.get("cookies", {}),
                "user_info": result.get("user_info", {}) or {},
                "full_state": result.get("full_state")
            }
            user_info = data["user_info"] or {}
            allow_enrichment = platform != PlatformType.INSTAGRAM

            # 鈿狅笍 淇2: 浼樺寲 enrich_account 璋冪敤閫昏緫锛岄伩鍏嶄笉蹇呰鐨勪簩娆℃祻瑙堝櫒鍚姩
            # 璇存槑锛歱oll_status 涓凡缁忓湪棣栨娴忚鍣ㄤ細璇濅腑鎻愬彇浜?user_info锛?
            # 浠呭綋鍏抽敭瀛楁纭疄缂哄け鏃舵墠闇€瑕佸啀娆″惎鍔ㄦ祻瑙堝櫒琛ュ叏
            try:
                from config.conf import PLAYWRIGHT_HEADLESS

                full_state = data.get("full_state")

                def _is_blank(value: Any) -> bool:
                    if value is None:
                        return True
                    if isinstance(value, str) and not value.strip():
                        return True
                    return False

                def _should_replace_name(current_name: Any, user_id: Any) -> bool:
                    if _is_blank(current_name):
                        return True
                    text = str(current_name).strip()
                    if text in {"-", "null"}:
                        return True
                    if user_id is not None and text == str(user_id).strip():
                        return True
                    if text.startswith(("unnamed_account", "account_", "pending_", "temp_")):
                        return True
                    return False

                def _needs_real_user_id(value: Any) -> bool:
                    if _is_blank(value):
                        return True
                    return _placeholder_identity_reason(value, session.get("account_id")) is not None

                needs_enrich = allow_enrichment and bool(full_state) and (
                    _needs_real_user_id(user_info.get("user_id"))
                    or _is_blank(user_info.get("avatar"))
                    or _should_replace_name(user_info.get("name"), user_info.get("user_id"))
                )

                if needs_enrich:
                    session["message"] = "登录已确认，正在补全账号信息，请稍候..."
                    logger.info(f"[Login] 妫€娴嬪埌淇℃伅缂哄け锛屽噯澶囪皟鐢╡nrich_account琛ュ叏: user_id={user_info.get('user_id')}, name={user_info.get('name')}, avatar={'瀛樺湪' if user_info.get('avatar') else '缂哄け'}")
                    enriched = await worker.enrich_account(
                        platform.value.lower(),
                        full_state,
                        headless=bool(PLAYWRIGHT_HEADLESS),
                        account_id=session.get("account_id"),
                    )

                    if enriched.get("user_id") and _needs_real_user_id(user_info.get("user_id")):
                        user_info["user_id"] = enriched.get("user_id")
                        logger.info(f"[Login] enrich琛ュ叏user_id: {enriched.get('user_id')}")

                    if enriched.get("name") and _should_replace_name(user_info.get("name"), user_info.get("user_id")):
                        user_info["name"] = enriched.get("name")
                        logger.info(f"[Login] enrich琛ュ叏name: {enriched.get('name')}")

                    if enriched.get("avatar") and _is_blank(user_info.get("avatar")):
                        user_info["avatar"] = enriched.get("avatar")
                        logger.info(f"[Login] enrich琛ュ叏avatar")

                    if enriched.get("extra"):
                        if not user_info.get("extra"):
                            user_info["extra"] = enriched.get("extra")
                        elif isinstance(user_info.get("extra"), dict) and isinstance(enriched.get("extra"), dict):
                            merged = dict(enriched.get("extra") or {})
                            merged.update(user_info.get("extra") or {})
                            user_info["extra"] = merged
                    data["user_info"] = user_info
                else:
                    logger.info(f"[Login] 淇℃伅宸插畬鏁达紝璺宠繃enrich_account璋冪敤: user_id={user_info.get('user_id')}, name={user_info.get('name')}")

                if allow_enrichment and (
                    _is_blank(user_info.get('user_id'))
                    or _should_replace_name(user_info.get('name'), user_info.get('user_id'))
                    or _is_blank(user_info.get('avatar'))
                ):
                    try:
                        from myUtils.fast_cookie_validator import FastCookieValidator

                        cookie_data = data.get('full_state') or {"cookies": data.get('cookies', []), "user_info": user_info}
                        validator = FastCookieValidator()
                        fast_result = await validator.validate_cookie_fast(
                            platform.value.lower(),
                            cookie_data=cookie_data,
                            account_id=session.get("account_id"),
                            fallback=False,
                        )
                        if fast_result.get('status') == 'valid':
                            if _needs_real_user_id(user_info.get('user_id')) and fast_result.get('user_id'):
                                user_info['user_id'] = fast_result.get('user_id')
                            if _should_replace_name(user_info.get('name'), user_info.get('user_id')) and fast_result.get('name'):
                                user_info['name'] = fast_result.get('name')
                            if _is_blank(user_info.get('avatar')) and fast_result.get('avatar'):
                                user_info['avatar'] = fast_result.get('avatar')
                            data['user_info'] = user_info
                            logger.info(
                                f"[Login] Fast validator琛ュ叏: user_id={user_info.get('user_id')}, name={user_info.get('name')}"
                            )
                    except Exception as fast_error:
                        logger.warning(f"[Login] Fast validator enrich failed (ignored): {fast_error}")
            except Exception as e:
                if not allow_enrichment:
                    raise
                logger.warning(f"[Login] Worker enrich failed (ignored): {e}")
                try:
                    from myUtils.fast_cookie_validator import FastCookieValidator

                    cookie_data = data.get("full_state") or {"cookies": data.get("cookies", []), "user_info": user_info}
                    validator = FastCookieValidator()
                    fast_result = await validator.validate_cookie_fast(
                        platform.value.lower(),
                        cookie_data=cookie_data,
                        account_id=session.get("account_id"),
                        fallback=False,
                    )
                    if fast_result.get("status") == "valid":
                        if _needs_real_user_id(user_info.get("user_id")) and fast_result.get("user_id"):
                            user_info["user_id"] = fast_result.get("user_id")
                        if _should_replace_name(user_info.get("name"), user_info.get("user_id")) and fast_result.get("name"):
                            user_info["name"] = fast_result.get("name")
                        if _is_blank(user_info.get("avatar")) and fast_result.get("avatar"):
                            user_info["avatar"] = fast_result.get("avatar")
                        data["user_info"] = user_info
                        logger.info(
                            f"[Login] Fast validator??: user_id={user_info.get('user_id')}, name={user_info.get('name')}"
                        )
                except Exception as fast_error:
                    logger.warning(f"[Login] Fast validator enrich failed (ignored): {fast_error}")

                if (
                    not _needs_real_user_id(user_info.get("user_id"))
                    and _should_replace_name(user_info.get("name"), user_info.get("user_id"))
                ):
                    user_info["name"] = str(user_info["user_id"])
                    data["user_info"] = user_info


            # 淇濆瓨鐧诲綍淇℃伅
            session["message"] = "登录已确认，正在保存登录状态和账号信息..."
            if platform == PlatformType.BILIBILI:
                await _save_bilibili_login(session, data)
            elif platform == PlatformType.XIAOHONGSHU:
                await _save_xiaohongshu_login(session, data)
            elif platform == PlatformType.DOUYIN:
                await _save_douyin_login(session, data)
            elif platform == PlatformType.KUAISHOU:
                await _save_kuaishou_login(session, data)
            elif platform == PlatformType.TENCENT:
                await _save_tencent_login(session, data)
            elif platform == PlatformType.TIKTOK:
                await _save_tiktok_login(session, data)
            elif platform == PlatformType.INSTAGRAM:
                persisted_id = await _save_instagram_login(session, data)
                # Only the local backend receives Instagram session cookies.
                result = {"status": status, "message": "Instagram 账号已保存", "account_id": persisted_id}

            try:
                session["message"] = "账号信息已保存，正在关联所选代理..."
                proxy_binding = _bind_login_proxy_after_success(session, user_info)
                if proxy_binding:
                    result["proxy_binding"] = {"bound": True, **proxy_binding}
                    result["message"] = "登录成功，已自动绑定所选代理"
            except Exception as bind_error:
                # Platform login is already persisted at this point. Surface a clear
                # warning without falsely reporting that the completed login failed.
                logger.error(f"[Login] Proxy auto-binding failed: {bind_error}")
                result["proxy_binding"] = {"bound": False, "error": str(bind_error)}
                result["message"] = f"登录成功，但代理自动绑定失败：{bind_error}"

        return LoginStatusResponse(
            success=True,
            status=status,
            message=result.get("message", ""),
            data=result if status == "confirmed" else None
        )
    except Exception as e:
        logger.error(f"[Login] Poll failed: platform={platform.value} session={session_id[:8]} error={str(e)}")
        if session.get("status") == "saving":
            return LoginStatusResponse(
                success=False,
                status="failed",
                message=str(e) or "登录确认后保存账号失败，请重新扫码",
                data=None,
            )
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/login/unified", summary="Unified login entry")
async def unified_login(
    platform: PlatformType = Query(..., description="骞冲彴绫诲瀷"),
    account_id: str = Query(..., description="璐﹀彿ID")
):
    """缁熶竴鐧诲綍鎺ュ彛 (寮哄埗API妯″紡)"""
    return {
        "success": True, 
        "method": "api", 
        "platform": platform, 
        "instructions": {
            "step1": {
                "method": "POST", 
                "url": f"/api/v1/auth/qrcode/generate?platform={platform.value}&account_id={account_id}", 
                "description": "Open Instagram login window" if platform == PlatformType.INSTAGRAM else "Generate QR code"
            },
            "step2": {
                "method": "GET", 
                "url": "/api/v1/auth/qrcode/poll?session_id={session_id}", 
                "description": "Poll status"
            }
        }
    }


async def _save_bilibili_login(session: dict, login_data: dict):
    """Save Bilibili login data."""
    try:
        account_id = session["account_id"]
        cookies_list = _normalize_cookie_list(login_data.get("cookies"))
        user_info = login_data.get("user_info", {}) or {}

        cookie_data = {
            "cookie_info": {
                "cookies": cookies_list
            },
            "token_info": {
                "user_id": user_info.get("user_id", "")
            },
            "user_info": {
                "user_id": user_info.get("user_id", ""),
                "username": user_info.get("username", ""),
                "avatar": user_info.get("avatar", "")
            }
        }

        user_info = _fill_user_info_from_cookie("bilibili", cookie_data, user_info)

        cookies_dir = Path(settings.COOKIE_FILES_DIR)
        cookies_dir.mkdir(parents=True, exist_ok=True)
        account_file = cookies_dir / f"bilibili_{account_id}.json"

        final_user_id = user_info.get("user_id") or ""
        if final_user_id:
            final_file = cookies_dir / f"bilibili_{final_user_id}.json"
        else:
            final_file = account_file

        with open(account_file, 'w', encoding='utf-8') as f:
            json.dump(cookie_data, f, ensure_ascii=False, indent=2)

        if final_file != account_file:
            try:
                if final_file.exists():
                    final_file.unlink()
                account_file.replace(final_file)
            except Exception:
                pass
            account_file = final_file

        logger.info(f"[Login] Bilibili login saved: account={account_id} file={account_file.name}")

        account_details = {
            'id': account_id,
            'name': _choose_name(user_info, "bilibili", account_id),
            'status': 'valid',
            'cookie': cookie_data,
            'user_id': user_info.get("user_id", ""),
            'avatar': user_info.get("avatar", ""),
            'note': session.get("note") or '-'
        }
        _merge_from_cookie_file(account_details, account_file, "bilibili")
        _reject_invalid_login_identity("bilibili", account_id, account_details)

        try:
            from myUtils.cookie_manager import cookie_manager
            cookie_manager.add_account(platform_name='bilibili', account_details=account_details)
        except Exception as e:
            logger.warning(f"[Login] Cookie manager update failed: {e}")
        _ensure_account_persisted("bilibili", account_id, account_details, account_file)

    except Exception as e:
        logger.error(f"[Login] Save Bilibili login failed: account={session.get('account_id')} error={str(e)}")
        raise

async def _save_xiaohongshu_login(session: dict, login_data: dict):
    """Save Xiaohongshu login data."""
    try:

        account_id = session["account_id"]
        cookie_str = login_data.get("cookie", "")
        # 鈿狅笍 淇1: 缁熶竴浣跨敤 user_info锛堣€屼笉鏄痩ogin_info锛夛紝涓巔oll_status淇濇寔涓€鑷?
        user_info = login_data.get("user_info", {}) or {}
        full_state = login_data.get("full_state")

        # 淇濆瓨鍒版枃浠?
        cookies_dir = Path(settings.COOKIE_FILES_DIR)
        cookies_dir.mkdir(parents=True, exist_ok=True)
        account_file = cookies_dir / f"xiaohongshu_{account_id}.json"

        if full_state:
            cookie_data = full_state
            # 鈿狅笍 鍏抽敭淇: Playwright鐨剆torage_state娌℃湁user_info锛岄渶瑕佹墜鍔ㄦ敞鍏?
            cookie_data["user_info"] = user_info
        else:
            cookie_data = {
                "cookie": cookie_str,
                "user_info": user_info
            }

        user_info = _fill_user_info_from_cookie("xiaohongshu", cookie_data, user_info)
        xhs_identity = _extract_xhs_identity_from_cookie_data(cookie_data)
        if xhs_identity.get("red_id"):
            user_info["user_id"] = xhs_identity["red_id"]
            user_info["red_id"] = xhs_identity["red_id"]
        if xhs_identity.get("name"):
            user_info["name"] = xhs_identity["name"]
            user_info["nickname"] = xhs_identity["name"]
        if xhs_identity.get("avatar"):
            user_info["avatar"] = xhs_identity["avatar"]
        cookie_data["user_info"] = user_info

        # Use user_id filename when available to avoid duplicate account_id cookies
        final_user_id = user_info.get("user_id") or ""
        if final_user_id:
            final_file = cookies_dir / f"xiaohongshu_{final_user_id}.json"
        else:
            final_file = account_file

        atomic_write_json(final_file, cookie_data)
        account_file = final_file

        logger.info(f"灏忕孩涔︾櫥褰曟垚鍔燂紝Cookie宸蹭繚瀛? {account_file}")

        account_details = {
            'id': account_id,
            'name': _choose_name(user_info, "xiaohongshu", account_id),
            'status': 'valid',
            'cookie': cookie_data,
            'user_id': user_info.get("user_id", ""),
            'avatar': user_info.get("avatar", ""),
            'note': session.get("note") or '-'
        }
        _merge_from_cookie_file(account_details, account_file, "xiaohongshu")

        logger.info(f"[Login] 灏忕孩涔﹁处鍙疯鎯? name={account_details['name']}, user_id={account_details['user_id']}")
        _reject_invalid_login_identity("xiaohongshu", account_id, account_details)

        # 鏇存柊鍒癱ookie绠＄悊鍣?
        try:
            from myUtils.cookie_manager import cookie_manager
            cookie_manager.add_account(platform_name='xiaohongshu', account_details=account_details)
        except Exception as e:
            logger.warning(f"鏇存柊cookie绠＄悊鍣ㄥけ璐? {e}")
        _ensure_account_persisted("xiaohongshu", account_id, account_details, account_file)

    except Exception as e:
        logger.error(f"淇濆瓨灏忕孩涔︾櫥褰曚俊鎭け璐? {e}")
        raise


async def _save_douyin_login(session: dict, login_data: dict):
    """Save Douyin login data."""
    try:

        account_id = session["account_id"]
        cookies_list = _normalize_cookie_list(login_data.get("cookies"))
        user_info = login_data.get("user_info", {}) or {}
        full_state = login_data.get("full_state")

        cookies_dir = Path(settings.COOKIE_FILES_DIR)
        cookies_dir.mkdir(parents=True, exist_ok=True)
        account_file = cookies_dir / f"douyin_{account_id}.json"

        if full_state:
            cookie_data = full_state
            # Inject user_info into storage_state when missing.
            cookie_data["user_info"] = user_info
        else:
            cookie_data = {
                "cookies": cookies_list,
                "user_info": user_info
            }

        user_info = _fill_user_info_from_cookie("douyin", cookie_data, user_info)

        final_user_id = user_info.get("user_id") or ""
        if final_user_id:
            final_file = cookies_dir / f"douyin_{final_user_id}.json"
        else:
            final_file = account_file

        with open(account_file, 'w', encoding='utf-8') as f:
            json.dump(cookie_data, f, ensure_ascii=False, indent=2)

        if final_file != account_file:
            try:
                if final_file.exists():
                    final_file.unlink()
                account_file.replace(final_file)
            except Exception:
                pass
            account_file = final_file

        logger.info(f"[Login] Douyin login saved: {account_file}")

        account_details = {
            'id': account_id,
            'name': _choose_name(user_info, "douyin", account_id),
            'status': 'valid',
            'login_status': 'logged_in',
            'cookie': cookie_data,
            'user_id': user_info.get("user_id", ""),
            'avatar': user_info.get("avatar", ""),
            'note': session.get("note") or '-'
        }
        _merge_from_cookie_file(account_details, account_file, "douyin")
        _reject_invalid_login_identity("douyin", account_id, account_details)

        # Update cookie manager.
        try:
            from myUtils.cookie_manager import cookie_manager
            cookie_manager.add_account(platform_name='douyin', account_details=account_details)
        except Exception as e:
            logger.warning(f"[Login] Cookie manager update failed: {e}")
        _ensure_account_persisted("douyin", account_id, account_details, account_file)

    except Exception as e:
        logger.error(f"[Login] Save Douyin login failed: {e}")
        raise

async def _save_kuaishou_login(session: dict, login_data: dict):
    """Save Kuaishou login data."""
    try:
        account_id = session["account_id"]
        cookies_list = _normalize_cookie_list(login_data.get("cookies"))
        user_info = login_data.get("user_info", {}) or {}
        full_state = login_data.get("full_state")

        cookies_dir = Path(settings.COOKIE_FILES_DIR)
        cookies_dir.mkdir(parents=True, exist_ok=True)
        account_file = cookies_dir / f"kuaishou_{account_id}.json"

        if full_state:
            cookie_data = full_state
            # Inject user_info into storage_state when missing.
            cookie_data["user_info"] = user_info
        else:
            cookie_data = {
                "cookies": cookies_list,
                "user_info": user_info
            }

        user_info = _fill_user_info_from_cookie("kuaishou", cookie_data, user_info)

        final_user_id = user_info.get("user_id") or ""
        if final_user_id:
            final_file = cookies_dir / f"kuaishou_{final_user_id}.json"
        else:
            final_file = account_file

        with open(account_file, 'w', encoding='utf-8') as f:
            json.dump(cookie_data, f, ensure_ascii=False, indent=2)

        if final_file != account_file:
            try:
                if final_file.exists():
                    final_file.unlink()
                account_file.replace(final_file)
            except Exception:
                pass
            account_file = final_file

        account_details = {
            'id': account_id,
            'name': _choose_name(user_info, "kuaishou", account_id),
            'status': 'valid',
            'cookie': cookie_data,
            'user_id': user_info.get("user_id", ""),
            'avatar': user_info.get("avatar", ""),
            'note': session.get("note") or '-'
        }
        _merge_from_cookie_file(account_details, account_file, "kuaishou")
        _reject_invalid_login_identity("kuaishou", account_id, account_details)

        # Update cookie manager.
        try:
            from myUtils.cookie_manager import cookie_manager
            cookie_manager.add_account(platform_name='kuaishou', account_details=account_details)
        except Exception as e:
            logger.warning(f"[Login] Cookie manager update failed: {e}")
        _ensure_account_persisted("kuaishou", account_id, account_details, account_file)

    except Exception as e:
        logger.error(f"[Login] Save Kuaishou login failed: {e}")
        raise


async def _save_tiktok_login(session: dict, login_data: dict):
    """Save TikTok login data."""
    try:
        account_id = session["account_id"]
        cookies_list = _normalize_cookie_list(login_data.get("cookies"))
        user_info = login_data.get("user_info", {}) or {}
        full_state = login_data.get("full_state")

        cookies_dir = Path(settings.COOKIE_FILES_DIR)
        cookies_dir.mkdir(parents=True, exist_ok=True)
        account_file = cookies_dir / f"tiktok_{account_id}.json"

        if full_state:
            cookie_data = full_state
            cookie_data["user_info"] = user_info
        else:
            cookie_data = {
                "cookies": cookies_list,
                "user_info": user_info,
            }

        user_info = _fill_user_info_from_cookie("tiktok", cookie_data, user_info)
        user_info = _prefer_tiktok_interface_identity(user_info)

        final_user_id = user_info.get("user_id") or ""
        if final_user_id:
            final_file = cookies_dir / f"tiktok_{final_user_id}.json"
        else:
            final_file = account_file

        with open(account_file, "w", encoding="utf-8") as f:
            json.dump(cookie_data, f, ensure_ascii=False, indent=2)

        if final_file != account_file:
            try:
                if final_file.exists():
                    final_file.unlink()
                account_file.replace(final_file)
            except Exception:
                pass
            account_file = final_file

        account_details = {
            "id": account_id,
            "name": _choose_name(user_info, "tiktok", account_id),
            "status": "valid",
            "cookie": cookie_data,
            "user_id": user_info.get("user_id", ""),
            "avatar": user_info.get("avatar", ""),
            "note": session.get("note") or "-",
        }
        _merge_from_cookie_file(account_details, account_file, "tiktok")
        _reject_invalid_login_identity("tiktok", account_id, account_details)

        try:
            from myUtils.cookie_manager import cookie_manager

            cookie_manager.add_account(platform_name="tiktok", account_details=account_details)
        except Exception as e:
            logger.warning(f"[Login] Cookie manager update failed: {e}")
        _ensure_account_persisted("tiktok", account_id, account_details, account_file)

    except Exception as e:
        logger.error(f"[Login] Save TikTok login failed: {e}")
        raise

async def _save_instagram_login(session: dict, login_data: dict) -> str:
    from app_new.platforms.instagram import instagram_session_user_id
    from myUtils.cookie_manager import cookie_manager
    from myUtils.login_status_checker import login_status_checker

    full_state = login_data.get("full_state")
    user_info = login_data.get("user_info") or {}
    cookies = full_state.get("cookies") if isinstance(full_state, dict) else None
    user_id = instagram_session_user_id(cookies) if isinstance(cookies, list) else None
    if not user_id or user_id != str(user_info.get("user_id") or ""):
        raise ValueError("Instagram 登录未完成，无法确认平台用户 ID")

    previous = cookie_manager.get_account_by_user_id(user_id, platform="instagram") or {}
    account_id = previous.get("account_id") or str(uuid.uuid5(uuid.NAMESPACE_URL, f"urn:instagram:user:{user_id}"))
    name = user_info.get("name") or previous.get("name") or f"Instagram {user_id}"
    avatar = user_info.get("avatar") or previous.get("avatar")
    cookie_data = {**full_state, "user_info": {"user_id": user_id, "name": name, "avatar": avatar}}
    cookie_manager.add_account("instagram", {
        "id": account_id,
        "user_id": user_id,
        "name": name,
        "avatar": avatar,
        "cookie": cookie_data,
        "note": session.get("note") or "-",
        "status": "valid",
    })
    account = cookie_manager.get_account_by_user_id(user_id, platform="instagram")
    if not account:
        raise RuntimeError("Instagram 登录已确认，账号保存失败")
    account_id = account["account_id"]
    login_status_checker.update_login_status(account_id, "instagram", "logged_in")
    return account_id


async def _save_tencent_login(session: dict, login_data: dict):
    """Save Tencent login data."""
    try:
        account_id = session["account_id"]
        cookies_list = _normalize_cookie_list(login_data.get("cookies"))
        user_info = login_data.get("user_info", {}) or {}
        full_state = login_data.get("full_state")

        # 淇濆瓨鍒版枃浠讹紙浼樺厛鐢?user_id 鍛藉悕锛岄伩鍏嶇敓鎴?tencent_account_* 涓存椂鏂囦欢锛?
        cookies_dir = Path(settings.COOKIE_FILES_DIR)
        cookies_dir.mkdir(parents=True, exist_ok=True)

        if full_state:
            cookie_data = full_state
            # 鈿狅笍 鍏抽敭淇: Playwright鐨剆torage_state娌℃湁user_info锛岄渶瑕佹墜鍔ㄦ敞鍏?
            cookie_data["user_info"] = user_info
        else:
            cookie_data = {
                "cookies": cookies_list,
                "user_info": user_info
            }

        user_info = _fill_user_info_from_cookie("channels", cookie_data, user_info)
        final_user_id = user_info.get("finder_username") or user_info.get("user_id") or ""
        account_user_id = user_info.get("user_id", "") or final_user_id
        _reject_identity_conflict("channels", account_id, account_user_id)
        temp_file = cookies_dir / f"tencent_{account_id}.json"
        if final_user_id:
            account_file = cookies_dir / f"channels_{final_user_id}.json"
        else:
            account_file = temp_file

        with open(account_file, 'w', encoding='utf-8') as f:
            json.dump(cookie_data, f, ensure_ascii=False, indent=2)
        if final_user_id and temp_file.exists():
            try:
                temp_file.unlink()
            except Exception:
                pass
            
        account_details = {
            'id': account_id,
            'name': _choose_name(user_info, "channels", account_id),
            'status': 'valid',
            'cookie': cookie_data,
            'user_id': account_user_id,
            'avatar': user_info.get("avatar", ""),
            'note': session.get("note") or '-'
        }
        _merge_from_cookie_file(account_details, account_file, "channels")
        _reject_invalid_login_identity("channels", account_id, account_details)

        # 鏇存柊Cookie绠＄悊鍣?
        try:
            from myUtils.cookie_manager import cookie_manager
            cookie_manager.add_account(platform_name='channels', account_details=account_details)
            cookie_manager.cleanup_duplicate_accounts()
            cookie_manager.cleanup_orphan_cookie_files()
        except Exception as e:
            logger.warning(f"鏇存柊cookie绠＄悊鍣ㄥけ璐? {e}")
        _ensure_account_persisted("channels", account_id, account_details, account_file)

    except Exception as e:
        logger.error(f"淇濆瓨瑙嗛鍙风櫥褰曚俊鎭け璐? {e}")
        raise


@router.delete("/sessions/{session_id}", summary="Delete login session")
async def delete_session(session_id: str):
    """Delete a login session."""
    session = login_sessions.get(session_id)
    if session and session.get("status") == "saving":
        # Closing the UI must not abort a confirmed login half-way through a
        # cookie/DB/IP-binding write. Keep its task and terminal result available.
        return {"success": True, "message": "登录已确认，账号将在后台继续保存，请检查账号列表"}
    session = login_sessions.pop(session_id, None)
    if session:
        task = session.get("poll_task")
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        try:
            from playwright_worker.client import get_worker_client

            await get_worker_client().cancel_session(session.get("worker_session_id", session_id))
        except Exception as exc:
            # The Worker also has TTL cleanup; the API session must still be
            # removed even if a browser process has already exited on its own.
            logger.warning(f"[Login] Failed to cancel Worker session {session_id[:8]}: {exc}")
        return {"success": True, "message": "登录会话已取消"}

    raise HTTPException(status_code=404, detail="登录会话不存在或已过期")


@router.get("/sessions/cleanup", summary="Cleanup expired sessions")
async def cleanup_sessions(max_age: int = Query(default=600, description="Maximum session age in seconds")):
    """Cleanup expired login sessions."""
    current_time = time.time()
    expired_sessions = [
        session_id
        for session_id, session in login_sessions.items()
        if current_time - session.get("finished_at", session.get("created_at", 0)) > max_age
        and not (session.get("poll_task") is not None and not session["poll_task"].done())
    ]

    for session_id in expired_sessions:
        del login_sessions[session_id]

    return {
        "success": True,
        "message": f"已清理 {len(expired_sessions)} 个过期登录会话",
        "cleaned": len(expired_sessions)
    }
