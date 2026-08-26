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
        db_path = Path(BASE_DIR) / "db" / "cookie_store.db"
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
        db_path = Path(BASE_DIR) / "db" / "cookie_store.db"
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
):
    """
    鐢熸垚鐧诲綍浜岀淮鐮?
    鎵€鏈夊钩鍙板潎閫氳繃姝ゆ帴鍙ｇ敓鎴愪簩缁寸爜銆?

    **NEW**: 浣跨敤 Playwright Worker 鐙珛杩涚▼澶勭悊锛岃В鍐充簨浠跺惊鐜啿绐?
    """
    try:
        logger.info(f"[Login] QR generation started: platform={platform.value} account={account_id}")

        # 浣跨敤 Playwright Worker 瀹㈡埛绔?
        from playwright_worker.client import get_worker_client
        worker = get_worker_client()
        worker_health = None
        try:
            worker_health = await worker.health_info()
        except Exception as _e:
            worker_health = {"status": "unreachable", "error": str(_e) or type(_e).__name__}

        # 璋冪敤 Worker 鐢熸垚浜岀淮鐮?
        from config.conf import PLAYWRIGHT_HEADLESS
        result = await worker.generate_qrcode(
            platform=platform.value.lower(),
            account_id=account_id,
            headless=bool(PLAYWRIGHT_HEADLESS)
        )

        session_id = result["session_id"]

        # 瀛樺偍浼氳瘽淇℃伅锛堢敤浜庡悗缁繚瀛橈級
        login_sessions[session_id] = {
            "platform": platform,
            "account_id": account_id,
            "note": note.strip(),
            "worker_session_id": session_id,  # Worker 鐨?session ID
            "status": "waiting",
            "created_at": time.time()
        }

        logger.info(f"[Login] QR generated successfully via Worker: platform={platform.value} session={session_id[:8]}")

        return QRCodeResponse(
            success=True,
            message=f"{platform.value} QR code generated",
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


@router.get("/qrcode/poll", response_model=LoginStatusResponse, summary="Poll login status")
async def poll_login_status(session_id: str = Query(..., description="鐧诲綍浼氳瘽ID")):
    """
    杞鐧诲綍鐘舵€?

    **NEW**: 閫氳繃 Playwright Worker 杞鐘舵€?
    """
    if session_id not in login_sessions:
        raise HTTPException(status_code=404, detail="登录会话不存在或已过期")

    session = login_sessions[session_id]
    platform = session["platform"]
    worker_session_id = session.get("worker_session_id", session_id)

    try:
        # 浣跨敤 Playwright Worker 瀹㈡埛绔疆璇?
        from playwright_worker.client import get_worker_client
        worker = get_worker_client()

        result = await worker.poll_status(worker_session_id)
        status = result["status"]
        session["status"] = status

        if status == "confirmed":
            logger.info(f"[Login] Login confirmed via Worker: platform={platform.value} session={session_id[:8]}")

            # 鏋勯€犳暟鎹粨鏋勪互鍏煎鍘熶繚瀛橀€昏緫
            data = {
                "cookies": result.get("cookies", {}),
                "user_info": result.get("user_info", {}) or {},
                "full_state": result.get("full_state")
            }
            user_info = data["user_info"] or {}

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

                needs_enrich = bool(full_state) and (
                    _needs_real_user_id(user_info.get("user_id"))
                    or _is_blank(user_info.get("avatar"))
                    or _should_replace_name(user_info.get("name"), user_info.get("user_id"))
                )

                if needs_enrich:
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

                if (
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

            del login_sessions[session_id]

        return LoginStatusResponse(
            success=True,
            status=status,
            message=result.get("message", ""),
            data=result if status == "confirmed" else None
        )
    except Exception as e:
        logger.error(f"[Login] Poll failed: platform={platform.value} session={session_id[:8]} error={str(e)}")
        if session.get("status") == "confirmed":
            login_sessions.pop(session_id, None)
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
                "description": "Generate QR code"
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
    if session_id in login_sessions:
        del login_sessions[session_id]
        return {"success": True, "message": "登录会话已删除"}

    raise HTTPException(status_code=404, detail="登录会话不存在或已过期")


@router.get("/sessions/cleanup", summary="Cleanup expired sessions")
async def cleanup_sessions(max_age: int = Query(default=600, description="Maximum session age in seconds")):
    """Cleanup expired login sessions."""
    current_time = time.time()
    expired_sessions = [
        session_id
        for session_id, session in login_sessions.items()
        if current_time - session.get("created_at", 0) > max_age
    ]

    for session_id in expired_sessions:
        del login_sessions[session_id]

    return {
        "success": True,
        "message": f"已清理 {len(expired_sessions)} 个过期登录会话",
        "cleaned": len(expired_sessions)
    }
