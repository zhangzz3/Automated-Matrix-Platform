"""Account warmup accessibility workspace.

The automation in this module is user-started assistive browser control. It is
bounded by the selected account, persona rules, duration limits, and task records.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import random
import re
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ....core import logger, settings
from fastapi_app.api.v1.accounts.services import _is_persisted_login_account
from fastapi_app.services.douyin_comment_lifecycle_service import douyin_comment_lifecycle_service
from fastapi_app.services.ip_pool_service import get_ip_pool_service
from fastapi_app.tasks.concurrency_controller import (
    AccountBusy,
    concurrency_controller,
)
from myUtils.cookie_manager import cookie_manager
from myUtils.playwright_context_factory import create_context_with_policy
from platforms.path_utils import resolve_cookie_file
from utils.playwright_provider import async_playwright


router = APIRouter(prefix="/account-warmup", tags=["养号管理"])

BEIJING_TZ = timezone(timedelta(hours=8))
DATA_PATH = Path(settings.DATA_DIR) / "db" / "account_warmup.json"
ERROR_SCREENSHOT_DIR = Path(settings.DATA_DIR) / "logs" / "account_warmup_errors"
_LOCK = threading.RLock()
_RUNNING_LOCK = threading.RLock()
_RUNNING_RECORDS: Dict[str, asyncio.Task] = {}
_WARMUP_QUEUE: deque[str] = deque()
_WARMUP_QUEUED_IDS: set[str] = set()
_WARMUP_ACTIVE_IDS: set[str] = set()
_WARMUP_QUEUE_EVENT: Optional[asyncio.Event] = None
_WARMUP_QUEUE_LOOP: Optional[asyncio.AbstractEventLoop] = None
_WARMUP_DISPATCHER_TASK: Optional[asyncio.Task] = None
_WARMUP_QUEUE_SEQUENCE = 0
_WARMUP_BROWSER_START_LOCK: Optional[asyncio.Lock] = None
_LAST_WARMUP_BROWSER_START_AT = 0.0
DOUYIN_COMMENT_PUBLISH_TIMEOUT_MS = 30000


def _get_warmup_max_concurrency() -> int:
    try:
        store = _load_store()
        configured = (store.get("settings") or {}).get("max_concurrency")
        if configured is not None:
            return min(20, max(1, int(configured)))
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(f"[AccountWarmup] Failed to read queue configuration: {exc}")

    raw_value = os.getenv("ACCOUNT_WARMUP_MAX_CONCURRENCY", "5")
    try:
        return min(20, max(1, int(raw_value)))
    except (TypeError, ValueError):
        return 5


def _get_warmup_start_stagger_range_seconds() -> tuple[int, int]:
    raw_value = os.getenv("ACCOUNT_WARMUP_START_STAGGER_SECONDS", "10-15")
    text = str(raw_value or "").strip()
    if "-" in text:
        left, right = text.split("-", 1)
        try:
            min_seconds = max(0, int(left.strip()))
            max_seconds = max(min_seconds, int(right.strip()))
            return min_seconds, max_seconds
        except (TypeError, ValueError):
            return 10, 15
    try:
        seconds = max(0, int(text))
        return seconds, seconds
    except (TypeError, ValueError):
        return 10, 15


def _find_warmup_system_chrome_path() -> Optional[str]:
    """Prefer the user's installed Chrome for visible warmup browsing when available."""
    candidates: List[str] = []
    for env_name in (
        "ACCOUNT_WARMUP_CHROME_PATH",
        "SYNAPSE_WARMUP_CHROME_PATH",
        "LOCAL_SYSTEM_CHROME_PATH",
    ):
        value = os.getenv(env_name)
        if value:
            candidates.append(value)

    candidates.extend([
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ])
    local_app_data = os.getenv("LOCALAPPDATA")
    if local_app_data:
        candidates.append(str(Path(local_app_data) / "Google" / "Chrome" / "Application" / "chrome.exe"))

    seen: set[str] = set()
    for raw_path in candidates:
        try:
            chrome_path = Path(raw_path).expanduser()
            key = str(chrome_path).lower()
            if key in seen:
                continue
            seen.add(key)
            if chrome_path.is_file():
                return str(chrome_path)
        except Exception:
            continue
    return None


def _build_warmup_launch_kwargs() -> Dict[str, Any]:
    launch_kwargs: Dict[str, Any] = {"args": ["--no-sandbox"]}
    chrome_path = _find_warmup_system_chrome_path()
    if chrome_path:
        launch_kwargs["executable_path"] = chrome_path
    return launch_kwargs


def _visible_warmup_context_options() -> Dict[str, Dict[str, int]]:
    width, height = 1920, 1080
    if sys.platform == "win32":
        try:
            import ctypes

            width = int(ctypes.windll.user32.GetSystemMetrics(0))
            height = int(ctypes.windll.user32.GetSystemMetrics(1))
        except Exception:
            pass
    width = max(1024, width)
    height = max(720, height)
    return {
        "viewport": {"width": width, "height": max(620, height - 100)},
        "screen": {"width": width, "height": height},
    }


def _warmup_disable_proxy() -> bool:
    raw_value = str(os.getenv("ACCOUNT_WARMUP_DISABLE_PROXY", "0") or "").strip().lower()
    return raw_value in {"1", "true", "yes", "on"}


def _warmup_ignore_policy_proxy() -> bool:
    raw_value = str(os.getenv("ACCOUNT_WARMUP_IGNORE_POLICY_PROXY", "1") or "").strip().lower()
    return raw_value not in {"0", "false", "no", "off"}


def _enum_value(value: Any) -> str:
    return str(getattr(value, "value", value) or "").strip().lower()


def _resolve_warmup_network(platform: str, account_id: str) -> Dict[str, Any]:
    """Resolve the account IP binding without falling back from a bound proxy."""
    from myUtils.account_network import resolve_account_network

    platform_label = PLATFORM_LABELS.get(platform, platform)
    network = resolve_account_network(
        account_id,
        platform=platform,
        ip_service=get_ip_pool_service(),
    )
    # Keep the warmup API's historical label for UI/test compatibility while
    # sharing the same strict resolver as publish, collection, and comments.
    if network.get("mode") == "unbound_direct":
        network = {
            **network,
            "mode": "unbound_default",
            "description": f"该{platform_label}账号未绑定IP资源，使用本机直连",
        }
    return network


def _resolve_tiktok_warmup_network(account_id: str) -> Dict[str, Any]:
    return _resolve_warmup_network("tiktok", account_id)


def _extract_public_ip(text: str) -> str:
    candidates: List[str] = []
    raw_text = str(text or "")
    for line in raw_text.splitlines():
        if line.strip().lower().startswith("ip="):
            candidates.append(line.split("=", 1)[1].strip())
    try:
        payload = json.loads(raw_text)
        if isinstance(payload, dict):
            candidates.extend([str(payload.get("ip") or ""), str(payload.get("origin") or "")])
        elif isinstance(payload, str):
            candidates.append(payload)
    except Exception:
        candidates.append(str(text or ""))

    for raw_candidate in candidates:
        for candidate in raw_candidate.replace(",", " ").split():
            normalized = candidate.strip().strip("[]")
            if normalized.lower().startswith("ip="):
                normalized = normalized.split("=", 1)[1].strip()
            try:
                return str(ipaddress.ip_address(normalized))
            except ValueError:
                continue
    return ""


async def _verify_warmup_browser_outbound_ip(
    browser: Any,
    network: Dict[str, Any],
    record_id: str,
    *,
    platform: str,
) -> str:
    platform_label = PLATFORM_LABELS.get(platform, platform)
    errors: List[str] = []
    verification_context = await browser.new_context()
    try:
        for check_url in (
            "https://www.cloudflare.com/cdn-cgi/trace",
            "https://api.ipify.org?format=json",
            "https://httpbin.org/ip",
        ):
            check_page = await verification_context.new_page()
            try:
                response = await check_page.goto(check_url, wait_until="domcontentloaded", timeout=20000)
                status = int(getattr(response, "status", 0) or 0)
                if status and not 200 <= status < 400:
                    raise RuntimeError(f"HTTP {status}")
                body_text = await check_page.locator("body").inner_text(timeout=5000)
                outbound_ip = _extract_public_ip(body_text)
                if not outbound_ip:
                    raise RuntimeError("响应中未找到公网IP")
                logger.info(
                    f"[AccountWarmup] {platform} outbound verified record={record_id} "
                    f"mode={network.get('mode')} ip_id={network.get('ip_id') or '-'} outbound={outbound_ip}"
                )
                return outbound_ip
            except Exception as exc:
                errors.append(f"{check_url}: {exc}")
            finally:
                try:
                    await check_page.close()
                except Exception:
                    pass
    finally:
        await verification_context.close()

    detail = "；".join(errors[-2:])
    if network.get("mode") == "bound_proxy":
        failure_reason = f"{platform_label}浏览器出口验证失败：{detail}"
        ip_id = str(network.get("ip_id") or "").strip()
        if ip_id:
            try:
                get_ip_pool_service().mark_ip_failed(ip_id, failure_reason)
            except Exception as exc:
                logger.exception(
                    f"[AccountWarmup] failed to mark proxy IP as failed "
                    f"record={record_id} ip_id={ip_id}: {exc}"
                )
        raise RuntimeError(
            f"{platform_label}账号绑定IP已失效，养号已停止且不会改用本机直连，"
            f"请更换或重新检测IP：{detail}"
        )
    logger.warning(
        f"[AccountWarmup] {platform} outbound check unavailable record={record_id} "
        f"mode={network.get('mode')}: {detail}"
    )
    return ""


async def _verify_tiktok_browser_outbound_ip(
    browser: Any,
    network: Dict[str, Any],
    record_id: str,
) -> str:
    return await _verify_warmup_browser_outbound_ip(
        browser,
        network,
        record_id,
        platform="tiktok",
    )


def _safe_launch_kwargs_for_log(launch_kwargs: Dict[str, Any]) -> Dict[str, Any]:
    safe_kwargs = dict(launch_kwargs)
    proxy = safe_kwargs.get("proxy")
    if isinstance(proxy, dict):
        safe_proxy = {"server": proxy.get("server", "")}
        if proxy.get("username"):
            safe_proxy["username"] = "***"
        if proxy.get("password"):
            safe_proxy["password"] = "***"
        safe_kwargs["proxy"] = safe_proxy
    return safe_kwargs


async def _create_warmup_browser_context(
    playwright: Any,
    *,
    platform: str,
    account: Dict[str, Any],
    storage_state: Any,
    record_id: str,
) -> tuple[Any, Any, Optional[Dict[str, Any]], Dict[str, Any], str]:
    account_id = str(account.get("account_id") or "").strip()
    if not account_id:
        raise RuntimeError(
            f"{PLATFORM_LABELS.get(platform, platform)}账号缺少账号ID，无法绑定稳定指纹"
        )
    if not str(account.get("user_id") or "").strip():
        raise RuntimeError(
            f"{PLATFORM_LABELS.get(platform, platform)}账号缺少用户标识，"
            "无法生成稳定指纹，请重新添加或同步账号"
        )
    network = _resolve_warmup_network(platform, account_id)

    launch_kwargs = _build_warmup_launch_kwargs()
    if network.get("proxy"):
        launch_kwargs["proxy"] = network["proxy"]

    browser_name = "系统 Chrome" if launch_kwargs.get("executable_path") else "内置 Chromium"
    logger.info(
        f"[AccountWarmup] browser={browser_name} platform={platform} "
        f"network={network.get('mode')} launch={_safe_launch_kwargs_for_log(launch_kwargs)}"
    )
    _update_record_fields(
        record_id,
        network_mode=network.get("mode"),
        proxy_ip_id=network.get("ip_id") or "",
        content_note=(
            f"{network.get('description')}；正在使用{browser_name}打开"
            f"{PLATFORM_LABELS.get(platform, platform)}养号入口"
        ),
    )

    # Only accounts with a bound proxy may use a proxy. Unbound accounts must
    # explicitly disable environment/system proxies and use local direct access.
    disable_proxy = network.get("mode") != "bound_proxy"
    ignore_policy_proxy = True
    policy_account_id: Optional[str] = account_id
    if network.get("mode") == "bound_proxy":
        disable_proxy = False
    elif network.get("mode") == "bound_direct":
        disable_proxy = True

    browser, context, fingerprint, _ = await create_context_with_policy(
        playwright,
        platform=platform,
        account_id=policy_account_id,
        headless=False,
        storage_state=storage_state,
        force_ephemeral=True,
        allow_shared_browser=True,
        launch_kwargs=launch_kwargs,
        disable_proxy=disable_proxy,
        ignore_policy_proxy=ignore_policy_proxy,
        # Patchright's init-script transport closes visible warmup pages with
        # ERR_CONNECTION_CLOSED. Keep the stable account-level context options,
        # Cookie state, and proxy policy, but do not use init-script injection.
        enable_fingerprint_init_script=False,
        enable_stealth_init_script=False,
        require_fingerprint=True,
        context_option_overrides=(
            _visible_warmup_context_options() if platform in {"tiktok", "instagram"} else None
        ),
    )
    return browser, context, fingerprint, network, browser_name


def _ensure_warmup_queue_event() -> asyncio.Event:
    global _WARMUP_QUEUE_EVENT, _WARMUP_QUEUE_LOOP
    loop = asyncio.get_running_loop()
    if _WARMUP_QUEUE_EVENT is None or _WARMUP_QUEUE_LOOP is not loop:
        _WARMUP_QUEUE_EVENT = asyncio.Event()
        _WARMUP_QUEUE_LOOP = loop
    return _WARMUP_QUEUE_EVENT


def _notify_warmup_dispatcher() -> None:
    event = _WARMUP_QUEUE_EVENT
    if event is not None:
        event.set()


def _queue_record_sort_key(record: Dict[str, Any]) -> tuple[int, str, str]:
    queue_order = _safe_int(record.get("queue_order"), 0)
    return (queue_order if queue_order > 0 else 2**31, str(record.get("created_at") or ""), str(record.get("id") or ""))


def _refresh_warmup_queue_metadata(store: Optional[Dict[str, Any]] = None) -> None:
    """Persist only queue presentation fields; execution remains warmup-local."""
    if store is None:
        store = _load_store()
    with _RUNNING_LOCK:
        queued_ids = set(_WARMUP_QUEUED_IDS)
        queue_ids = [record_id for record_id in _WARMUP_QUEUE if record_id in queued_ids]
    changed = False
    positions = {record_id: index for index, record_id in enumerate(queue_ids, start=1)}
    for record in store.get("records", []):
        record_id = str(record.get("id") or "")
        next_position = positions.get(record_id) if record_id in queued_ids else None
        if record.get("queue_position") != next_position:
            record["queue_position"] = next_position
            changed = True
    if changed:
        _save_store(store)


def _restore_warmup_queue_from_store(store: Dict[str, Any]) -> None:
    """Rehydrate persisted queued warmup records after a backend restart."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return

    candidates = sorted(
        (
            record
            for record in store.get("records", [])
            if record.get("status") == "queued"
        ),
        key=_queue_record_sort_key,
    )
    restored = False
    with _RUNNING_LOCK:
        for record in candidates:
            record_id = str(record.get("id") or "")
            if not record_id or record_id in _WARMUP_QUEUED_IDS or record_id in _WARMUP_ACTIVE_IDS:
                continue
            _WARMUP_QUEUE.append(record_id)
            _WARMUP_QUEUED_IDS.add(record_id)
            restored = True
    if restored:
        _refresh_warmup_queue_metadata(store)
        _ensure_warmup_dispatcher()
        _notify_warmup_dispatcher()


def _ensure_warmup_dispatcher() -> None:
    global _WARMUP_DISPATCHER_TASK
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    if _WARMUP_DISPATCHER_TASK is None or _WARMUP_DISPATCHER_TASK.done():
        _WARMUP_DISPATCHER_TASK = asyncio.create_task(_warmup_dispatcher())


def _get_warmup_browser_start_lock() -> asyncio.Lock:
    global _WARMUP_BROWSER_START_LOCK
    if _WARMUP_BROWSER_START_LOCK is None:
        _WARMUP_BROWSER_START_LOCK = asyncio.Lock()
    return _WARMUP_BROWSER_START_LOCK


async def _wait_for_warmup_browser_start_slot(record_id: str) -> None:
    global _LAST_WARMUP_BROWSER_START_AT
    min_seconds, max_seconds = _get_warmup_start_stagger_range_seconds()
    async with _get_warmup_browser_start_lock():
        now = time.monotonic()
        if _LAST_WARMUP_BROWSER_START_AT > 0 and max_seconds > 0:
            delay_seconds = random.randint(min_seconds, max_seconds)
            wait_seconds = max(0.0, (_LAST_WARMUP_BROWSER_START_AT + delay_seconds) - now)
            if wait_seconds > 0:
                logger.info(
                    f"[AccountWarmup] browser start stagger record={record_id} wait_seconds={wait_seconds:.1f}"
                )
                _update_record_fields(
                    record_id,
                    content_note=f"等待浏览器错峰启动，约 {int(wait_seconds)} 秒后打开",
                )
                await asyncio.sleep(wait_seconds)
        _LAST_WARMUP_BROWSER_START_AT = time.monotonic()


def _now() -> str:
    return datetime.now(BEIJING_TZ).isoformat(timespec="seconds")


async def _save_error_screenshot(page: Any, record_id: str) -> Optional[str]:
    if not page:
        return None
    try:
        if getattr(page, "is_closed", None) and page.is_closed():
            return None
    except Exception:
        pass
    try:
        ERROR_SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(BEIJING_TZ).strftime("%Y%m%d_%H%M%S")
        screenshot_path = ERROR_SCREENSHOT_DIR / f"{record_id}_{timestamp}.png"
        await page.screenshot(path=str(screenshot_path), full_page=False)
        return str(screenshot_path)
    except Exception as screenshot_error:
        logger.warning(f"[AccountWarmup] failed to save error screenshot record={record_id}: {screenshot_error}")
        return None


async def _douyin_comment_verification_required(page: Any) -> bool:
    try:
        return bool(await page.evaluate(
            """() => {
                const text = document.body.innerText || "";
                return text.includes("接收短信验证码") ||
                    text.includes("获取验证码") ||
                    text.includes("使用原设备扫码") ||
                    (text.includes("为确保是本人操作") && text.includes("验证码"));
            }"""
        ))
    except Exception:
        return False


async def _wait_for_douyin_comment_verification(page: Any, timeout_seconds: int = 120) -> bool:
    """Keep waiting until the operator finishes the manual verification.

    There is no hard deadline: the browser window stays open and this loop
    keeps polling, so a captcha can always be completed by hand. A reminder is
    logged every ``timeout_seconds`` (default 2 minutes). Returns False only
    when the page is gone, so callers must not treat it as "give up and stop".
    """
    waited = 0
    interval = 2
    reminder = max(10, int(timeout_seconds))
    while True:
        try:
            if not await _douyin_comment_verification_required(page):
                return True
            await page.wait_for_timeout(interval * 1000)
        except Exception as exc:  # noqa: BLE001 - page closed or navigated away
            logger.warning(f"[AccountWarmup] verification wait interrupted: {exc}")
            return False
        waited += interval
        if waited % reminder == 0:
            logger.info(
                "[AccountWarmup] still waiting for manual verification "
                f"({waited}s) - finish the captcha in the browser window"
            )


DEFAULT_RULES: Dict[str, Any] = {
    "platform": "douyin",
    "interaction_mode": "accessibility_auto_assist",
    "suggestions": {
        "like": True,
        "favorite": True,
        "comment": True,
        "follow": True,
        "browse_comment": True,
        "live_visit": True,
        "publish": False,
    },
    "probabilities": {
        "like": 0.23,
        "comment": 0.11,
        "favorite": 0.12,
        "follow": 0.1,
        "browse_comment": 0.5,
    },
    "timing": {
        "browse_min_minutes": 20,
        "browse_max_minutes": 30,
        "video_min_seconds": 8,
        "video_max_seconds": 25,
        "live_min_seconds": 180,
        "live_max_seconds": 300,
        "qualified_watch_seconds": 0,
        "keyword_switch_min_swipes": 4,
        "keyword_switch_max_swipes": 8,
    },
    "boosts": {
        "like": 1.15,
        "comment": 1,
        "favorite": 1.1,
        "follow": 1,
        "browse_comment": 1,
    },
    "runtime": {
        "max_daily_minutes": 60,
        "allowed_windows": [{"start": "00:00", "end": "12:00"}, {"start": "12:00", "end": "24:00"}],
        "forbidden_windows": [{"start": "00:00", "end": "06:00"}],
        "publish_min_time": "19:00",
        "publish_max_time": "20:00",
    },
    "copy_library": {
        "comment_templates": [
            "这个知识点讲得很清楚，感谢分享。",
            "内容比较实用，已经记下来了。",
        ],
        "search_keywords": [
            "育儿科普",
            "儿童营养",
            "家庭教育",
            "宝妈干货",
            "学习习惯",
            "儿童健康辟谣",
            "家庭护理常识",
            "科学育儿",
        ],
        "blocked_keywords": [
            "搞笑",
            "娱乐",
            "剧情",
            "带货",
            "直播切片",
            "玄学",
            "偏方",
            "相亲",
            "电影解说",
            "游戏",
        ],
    },
}

DEFAULT_STAGE_RULE: Dict[str, Any] = {
    "suggestions": DEFAULT_RULES["suggestions"],
    "probabilities": {
        "like": 0.13,
        "comment": 0.11,
        "favorite": 0.12,
        "follow": 0.1,
        "browse_comment": 0.11,
    },
    "timing": DEFAULT_RULES["timing"],
    "boosts": DEFAULT_RULES["boosts"],
    "runtime": DEFAULT_RULES["runtime"],
}

DEFAULT_TIKTOK_STAGE_RULE = deepcopy(DEFAULT_STAGE_RULE)
DEFAULT_TIKTOK_STAGE_RULE["timing"] = {
    **DEFAULT_TIKTOK_STAGE_RULE["timing"],
    "video_min_seconds": 15,
    "video_max_seconds": 25,
    "qualified_watch_seconds": 5,
}

DEFAULT_RULES["rule_sets"] = {
    "douyin_1_3": deepcopy(DEFAULT_STAGE_RULE),
    "douyin_4_7": deepcopy(DEFAULT_STAGE_RULE),
    "xiaohongshu_1_3": deepcopy(DEFAULT_STAGE_RULE),
    "xiaohongshu_4_7": deepcopy(DEFAULT_STAGE_RULE),
    "kuaishou_1_3": deepcopy(DEFAULT_STAGE_RULE),
    "kuaishou_4_7": deepcopy(DEFAULT_STAGE_RULE),
    "tiktok_1_3": deepcopy(DEFAULT_TIKTOK_STAGE_RULE),
    "tiktok_4_7": deepcopy(DEFAULT_TIKTOK_STAGE_RULE),
    "instagram_1_3": deepcopy(DEFAULT_TIKTOK_STAGE_RULE),
    "instagram_4_7": deepcopy(DEFAULT_TIKTOK_STAGE_RULE),
}
DEFAULT_RULES["active_stage"] = "1_3"


DEFAULT_PERSONA: Dict[str, Any] = {
    "id": "persona_baoma_growth",
    "name": "宝妈-长高",
    "positioning": "90 后普通工薪全职宝妈，家里有一名 6 岁男宝",
    "description": "定位于儿童记忆力提升与家庭学习教育领域，面向 3-12 岁孩子家长，持续输出记忆训练、背诵技巧、专注力等内容。",
    "status": "normal",
    "sort_order": 0,
    "business_unit": "",
    "creator": "系统",
    "remark": "",
    "rules": DEFAULT_RULES,
}


def _deep_merge(base: Dict[str, Any], override: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    result = deepcopy(base)
    if not isinstance(override, dict):
        return result
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _default_store() -> Dict[str, Any]:
    now = _now()
    return {
        "version": 1,
        "personas": [],
        "bindings": [],
        "records": [],
        "settings": {},
        "updated_at": now,
    }


def _migrate_tiktok_watch_window(store: Dict[str, Any]) -> bool:
    changed = False
    for persona in store.get("personas", []):
        rule_sets = ((persona.get("rules") or {}).get("rule_sets") or {})
        for stage_key in ("tiktok_1_3", "tiktok_4_7"):
            timing = ((rule_sets.get(stage_key) or {}).get("timing") or {})
            if _safe_int(timing.get("video_min_seconds"), 0) == 12 and _safe_int(timing.get("video_max_seconds"), 0) == 35:
                timing["video_min_seconds"] = 15
                timing["video_max_seconds"] = 25
                changed = True
    return changed


def _read_store_file(path: Path) -> Dict[str, Any]:
    store = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(store, dict):
        raise ValueError("warmup store root must be object")
    for key in ("personas", "bindings", "records"):
        if key in store and not isinstance(store[key], list):
            raise ValueError(f"warmup store {key} must be list")
    if "settings" in store and not isinstance(store["settings"], dict):
        raise ValueError("warmup store settings must be object")
    return store


def _atomic_write_store_file(path: Path, text: str) -> None:
    """Never truncate the live store, even if writing or replacing fails."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _load_store() -> Dict[str, Any]:
    with _LOCK:
        backup_path = DATA_PATH.with_suffix(".json.bak")
        try:
            if DATA_PATH.exists():
                store = _read_store_file(DATA_PATH)
            elif backup_path.exists():
                store = _read_store_file(backup_path)
                _atomic_write_store_file(DATA_PATH, json.dumps(store, ensure_ascii=False, indent=2))
                logger.warning("[AccountWarmup] Restored missing store from backup")
            else:
                store = _default_store()
                _save_store(store)
        except Exception as exc:
            logger.error(f"[AccountWarmup] Failed to read store: {exc}")
            try:
                store = _read_store_file(backup_path)
                # Preserve evidence; never silently replace corrupt data with defaults.
                if DATA_PATH.exists():
                    corrupt_path = DATA_PATH.with_name(
                        f"{DATA_PATH.stem}.corrupt-{uuid.uuid4().hex}.json"
                    )
                    corrupt_path.write_bytes(DATA_PATH.read_bytes())
                _atomic_write_store_file(DATA_PATH, json.dumps(store, ensure_ascii=False, indent=2))
                logger.warning("[AccountWarmup] Recovered damaged store from validated backup")
            except Exception as recovery_exc:
                logger.error(f"[AccountWarmup] Store recovery failed: {recovery_exc}")
                raise HTTPException(
                    status_code=500,
                    detail="养号配置读取失败，且无可用备份；原文件已保留，请勿清空或覆盖",
                ) from exc

        store.setdefault("personas", [])
        store.setdefault("bindings", [])
        store.setdefault("records", [])
        store.setdefault("settings", {})
        if _migrate_tiktok_watch_window(store):
            _save_store(store)
        return store


def _save_store(store: Dict[str, Any]) -> None:
    with _LOCK:
        store["updated_at"] = _now()
        # Serialize before touching either file. Keep the previous valid snapshot.
        text = json.dumps(store, ensure_ascii=False, indent=2)
        backup_text = text
        if DATA_PATH.exists():
            previous = _read_store_file(DATA_PATH)
            backup_text = json.dumps(previous, ensure_ascii=False, indent=2)
        _atomic_write_store_file(DATA_PATH.with_suffix(".json.bak"), backup_text)
        _atomic_write_store_file(DATA_PATH, text)


def _public_persona(item: Dict[str, Any]) -> Dict[str, Any]:
    persona = deepcopy(item)
    persona["rules"] = _deep_merge(DEFAULT_RULES, persona.get("rules"))
    for stage_rule in persona["rules"].get("rule_sets", {}).values():
        if isinstance(stage_rule, dict):
            stage_rule.pop("copy_library", None)
    return persona


def _find_by_id(items: List[Dict[str, Any]], item_id: str) -> Optional[Dict[str, Any]]:
    return next((item for item in items if item.get("id") == item_id), None)


def _parse_beijing_time(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except Exception:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=BEIJING_TZ)
    return parsed.astimezone(BEIJING_TZ)


def _warmup_stage_for_account(store: Dict[str, Any], account_id: str) -> tuple[str, int]:
    account_id = str(account_id or "")
    started_dates: List[datetime] = []
    for record in store.get("records", []):
        if str(record.get("account_id") or "") != account_id:
            continue
        started_at = _parse_beijing_time(record.get("started_at") or record.get("created_at"))
        if started_at:
            started_dates.append(started_at)
    if not started_dates:
        return "1_3", 1
    first_day = min(started_dates).date()
    warmup_day = max(1, (datetime.now(BEIJING_TZ).date() - first_day).days + 1)
    return ("1_3" if warmup_day <= 3 else "4_7"), warmup_day


def _stage_label(active_stage: str, warmup_day: int) -> str:
    stage_name = "1-3 天策略" if active_stage == "1_3" else "4-7 天策略"
    return f"全自动 · 第 {warmup_day} 天 · {stage_name}"


def _reconcile_warmup_records(store: Dict[str, Any]) -> bool:
    """Close stale running records so the UI and account locks do not get stuck."""
    _restore_warmup_queue_from_store(store)
    now_dt = datetime.now(BEIJING_TZ)
    changed = False
    tasks_to_cancel: List[asyncio.Task] = []

    with _RUNNING_LOCK:
        running_tasks = dict(_RUNNING_RECORDS)

    for record in store.get("records", []):
        if record.get("status") not in {"queued", "running"}:
            continue

        record_id = str(record.get("id") or "")
        task = running_tasks.get(record_id)
        task_active = bool(task and not task.done())
        started_at = _parse_beijing_time(record.get("started_at") or record.get("created_at"))
        updated_at = _parse_beijing_time(record.get("updated_at"))
        planned_minutes = max(1, min(_safe_int(record.get("planned_minutes"), 20), 240))
        deadline = started_at + timedelta(minutes=planned_minutes) if started_at else None
        overdue = record.get("status") == "running" and bool(deadline and now_dt >= deadline + timedelta(seconds=15))
        # Queued records are persisted FIFO work, not orphaned tasks. They may
        # legitimately wait longer than three minutes when the five browser
        # slots are occupied, and are rehydrated into the warmup queue above.
        orphaned = (
            record.get("status") == "running"
            and not task_active
            and bool(updated_at and now_dt >= updated_at + timedelta(minutes=3))
        )

        if overdue:
            if task_active and task:
                tasks_to_cancel.append(task)
            record["status"] = "finished"
            record["summary"] = record.get("summary") or "自动辅助执行完成"
            if str(record.get("summary") or "").startswith("自动辅助执行已启动"):
                record["summary"] = "自动辅助执行完成"
            record["content_note"] = "已达到计划时长，自动结束任务"
            record["finished_at"] = record.get("finished_at") or _now()
            record["updated_at"] = _now()
            changed = True
        elif orphaned:
            counts = record.get("action_counts") if isinstance(record.get("action_counts"), dict) else {}
            has_actions = any(int(value or 0) > 0 for value in counts.values())
            record["status"] = "finished" if has_actions else "failed"
            record["summary"] = "自动辅助执行完成" if has_actions else "自动辅助执行中断"
            record["content_note"] = (
                "任务执行进程已结束，已按现有操作记录自动收口"
                if has_actions
                else "后端任务已停止或重启，记录已自动结束，请重新启动任务"
            )
            record["finished_at"] = record.get("finished_at") or _now()
            record["updated_at"] = _now()
            changed = True

    if tasks_to_cancel:
        with _RUNNING_LOCK:
            for task in tasks_to_cancel:
                try:
                    task.cancel()
                except Exception:
                    pass
            for record_id, task in list(_RUNNING_RECORDS.items()):
                if task in tasks_to_cancel:
                    _RUNNING_RECORDS.pop(record_id, None)

    _refresh_warmup_queue_metadata(store)

    return changed


def _record_status(record_id: str) -> str:
    try:
        store = _load_store()
        if _reconcile_warmup_records(store):
            _save_store(store)
        record = _find_by_id(store["records"], record_id)
        return str(record.get("status") or "") if record else ""
    except Exception:
        return ""


def _update_record_fields(record_id: str, **updates: Any) -> Optional[Dict[str, Any]]:
    store = _load_store()
    record = _find_by_id(store["records"], record_id)
    if not record:
        return None
    counts = updates.pop("action_counts", None)
    if isinstance(counts, dict):
        merged = dict(record.get("action_counts") or {})
        for key, value in counts.items():
            try:
                merged[key] = int(value)
            except Exception:
                continue
        record["action_counts"] = merged
    for key, value in updates.items():
        if value is not None:
            record[key] = value
    record["updated_at"] = _now()
    _save_store(store)
    return record


def _persist_action_counts(record_id: str, counts: Dict[str, int]) -> None:
    if record_id:
        _update_record_fields(record_id, action_counts=counts)


def _account_display_name(account: Dict[str, Any]) -> str:
    platform = str(account.get("platform") or "").strip().lower()
    user_id = str(account.get("user_id") or "").strip()
    if platform == "tiktok" and user_id and not user_id.isdigit():
        # TikTok post/item_list supplies the visible username in user_id.
        # Prefer it over historical numeric names saved by older login flows.
        for key in ("original_name", "name"):
            saved_name = str(account.get(key) or "").strip()
            if saved_name and not saved_name.isdigit():
                return saved_name
        return user_id
    for key in ("original_name", "name", "user_id", "account_id"):
        value = account.get(key)
        if value:
            return str(value)
    return "未命名账号"


SUPPORTED_WARMUP_PLATFORMS = {"douyin", "xiaohongshu", "kuaishou", "tiktok", "instagram"}
PLATFORM_LABELS = {
    "douyin": "抖音",
    "xiaohongshu": "小红书",
    "kuaishou": "快手",
    "tiktok": "TikTok",
    "instagram": "Instagram",
}
PLATFORM_SEARCH_URLS = {
    "douyin": "https://www.douyin.com/search/{keyword}?type=video",
    "xiaohongshu": "https://www.xiaohongshu.com/search_result?keyword={keyword}&source=web_search_result_notes",
    "kuaishou": "https://www.kuaishou.com/search/video?searchKey={keyword}",
    "tiktok": "https://www.tiktok.com/search?q={keyword}",
}
PLATFORM_HOME_URLS = {
    "douyin": "https://creator.douyin.com/creator-micro/home",
    "xiaohongshu": "https://creator.xiaohongshu.com",
    "kuaishou": "https://www.kuaishou.com/new-reco",
    "tiktok": "https://www.tiktok.com/foryou",
}


def _platform_accounts(platforms: Optional[set[str]] = None) -> List[Dict[str, Any]]:
    rows = cookie_manager.list_flat_accounts()
    accounts = []
    for row in rows:
        if not _is_persisted_login_account(row):
            continue
        platform = str(row.get("platform") or "").strip().lower()
        if platforms is not None and platform not in platforms:
            continue
        account_id = str(row.get("account_id") or "")
        if not account_id:
            continue
        accounts.append({
            "account_id": account_id,
            "name": _account_display_name(row),
            "user_id": row.get("user_id") or "",
            "note": row.get("note") or "",
            "cookie_file": row.get("cookie_file") or row.get("cookieFile") or "",
            "avatar": row.get("avatar") or "",
            "status": row.get("status") or "",
            "platform": platform,
            "platform_name": PLATFORM_LABELS.get(platform, platform),
        })
    return accounts


def _douyin_accounts() -> List[Dict[str, Any]]:
    return _platform_accounts({"douyin"})


def _warmup_accounts() -> List[Dict[str, Any]]:
    return _platform_accounts(SUPPORTED_WARMUP_PLATFORMS)


def _account_identity(account: Dict[str, Any]) -> Dict[str, str]:
    return {
        "account_id": str(account.get("account_id") or ""),
        "account_name": str(account.get("name") or ""),
        "user_id": str(account.get("user_id") or ""),
        "cookie_file": str(account.get("cookie_file") or account.get("cookieFile") or ""),
        "platform": str(account.get("platform") or "").strip().lower(),
    }


def _sync_binding_account(binding: Dict[str, Any], account: Dict[str, Any]) -> bool:
    identity = _account_identity(account)
    changed = False
    for source_key, target_key in (
        ("account_id", "account_id"),
        ("account_name", "account_name"),
        ("user_id", "user_id"),
        ("cookie_file", "cookie_file"),
        ("platform", "platform"),
    ):
        value = identity.get(source_key) or ""
        if value and binding.get(target_key) != value:
            binding[target_key] = value
            changed = True
    if changed:
        binding["updated_at"] = _now()
    return changed


def _resolve_binding_account(binding: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    accounts = _warmup_accounts()
    account_id = str(binding.get("account_id") or "")
    for account in accounts:
        if account.get("account_id") == account_id:
            return account

    platform = str(binding.get("platform") or "").strip().lower()
    candidates = [item for item in accounts if str(item.get("platform") or "").strip().lower() == platform]
    if not candidates:
        return None

    user_id = str(binding.get("user_id") or "")
    if user_id:
        matched = [item for item in candidates if str(item.get("user_id") or "") == user_id]
        if len(matched) == 1:
            return matched[0]

    cookie_file = str(binding.get("cookie_file") or "")
    if cookie_file:
        matched = [
            item for item in candidates
            if str(item.get("cookie_file") or item.get("cookieFile") or "") == cookie_file
        ]
        if len(matched) == 1:
            return matched[0]

    account_name = str(binding.get("account_name") or "")
    if account_name:
        matched = [item for item in candidates if str(item.get("name") or "") == account_name]
        if len(matched) == 1:
            return matched[0]

    if len(candidates) == 1:
        return candidates[0]
    return None


def _repair_binding_account(store: Dict[str, Any], binding: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    account = _resolve_binding_account(binding)
    if not account:
        return None
    changed = _sync_binding_account(binding, account)
    new_account_id = str(binding.get("account_id") or "")
    for record in store.get("records", []):
        if record.get("binding_id") != binding.get("id"):
            continue
        if record.get("account_id") != new_account_id:
            record["account_id"] = new_account_id
            record["account_name"] = binding.get("account_name") or record.get("account_name") or ""
            record["platform"] = binding.get("platform") or record.get("platform") or ""
            record["updated_at"] = _now()
            changed = True
        if record.get("content_note") == "账号不存在；浏览器将保留 3 分钟方便查看卡住位置":
            record["content_note"] = "账号已重新关联，可重新执行"
            record["updated_at"] = _now()
            changed = True
    if changed:
        _save_store(store)
    return account


def _safe_int(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except Exception:
        return fallback


def _safe_float(value: Any, fallback: float) -> float:
    try:
        return float(value)
    except Exception:
        return fallback


def _should_act(probability: Any) -> bool:
    return random.random() < max(0.0, min(1.0, _safe_float(probability, 0.0)))


def _choose_comment(rules: Dict[str, Any]) -> str:
    comments = rules.get("copy_library", {}).get("comment_templates") or []
    comments = [str(item).strip() for item in comments if str(item).strip()]
    return random.choice(comments) if comments else ""


def _random_ms(min_ms: int, max_ms: int) -> int:
    return random.randint(max(0, min_ms), max(min_ms, max_ms))


async def _human_delay(page: Any, min_ms: int = 300, max_ms: int = 1200) -> None:
    await page.wait_for_timeout(_random_ms(min_ms, max_ms))


def _typing_delay() -> int:
    return _random_ms(35, 120)


def _next_watch_seconds(min_watch: int, max_watch: int, deadline: float) -> int:
    remaining_seconds = max(0, int(deadline - time.monotonic()))
    if remaining_seconds <= 0:
        return 0
    return min(random.randint(min_watch, max_watch), remaining_seconds)


async def _watch_with_natural_motion(page: Any, seconds: int) -> None:
    if seconds <= 1:
        await page.wait_for_timeout(max(0, seconds) * 1000)
        return
    first_wait = random.randint(1, max(1, seconds - 1))
    await page.wait_for_timeout(first_wait * 1000)
    try:
        size = page.viewport_size or {"width": 1280, "height": 720}
        await page.mouse.move(
            random.randint(int(size["width"] * 0.25), int(size["width"] * 0.78)),
            random.randint(int(size["height"] * 0.22), int(size["height"] * 0.78)),
            steps=random.randint(4, 12),
        )
    except Exception:
        pass
    await page.wait_for_timeout(max(1, seconds - first_wait) * 1000)


async def _douyin_video_signature(page: Any) -> str:
    try:
        return str(await page.evaluate(
            """() => {
                const video = document.querySelector('video');
                const src = video ? (video.currentSrc || video.src || '') : '';
                const text = (document.body.innerText || '').slice(0, 600);
                return `${location.href}||${src}||${text}`;
            }"""
        ))
    except Exception:
        return ""


async def _advance_douyin_video(page: Any) -> bool:
    before = await _douyin_video_signature(page)
    size = page.viewport_size or {"width": 1280, "height": 720}

    async def changed() -> bool:
        await _human_delay(page, 1400, 2600)
        after = await _douyin_video_signature(page)
        return bool(after and after != before and await _is_douyin_video_page(page))

    try:
        await page.evaluate("""() => {
            const active = document.activeElement;
            if (active && active.blur) active.blur();
        }""")
    except Exception:
        pass

    attempts = [
        ("click_arrow", None),
        ("wheel", None),
        ("pagedown", None),
        ("js_key", None),
    ]
    for action, _ in attempts:
        try:
            if action == "click_arrow":
                await page.mouse.click(int(size["width"] * 0.45), int(size["height"] * 0.45))
                await _human_delay(page, 250, 800)
                await page.keyboard.press("ArrowDown")
            elif action == "wheel":
                await page.mouse.move(int(size["width"] * 0.46), int(size["height"] * 0.50))
                await page.mouse.wheel(0, random.randint(850, 1400))
            elif action == "pagedown":
                await page.keyboard.press("PageDown")
            elif action == "js_key":
                await page.evaluate(
                    """() => {
                        for (const target of [document.activeElement, document.body, document, window]) {
                            if (!target) continue;
                            target.dispatchEvent(new KeyboardEvent('keydown', {
                                key: 'ArrowDown',
                                code: 'ArrowDown',
                                keyCode: 40,
                                which: 40,
                                bubbles: true,
                                cancelable: true
                            }));
                        }
                    }"""
                )
            if await changed():
                return True
        except Exception:
            continue
    return False


def _copy_library_keywords(rules: Dict[str, Any]) -> List[str]:
    keywords = rules.get("copy_library", {}).get("search_keywords") or []
    return [str(item).strip() for item in keywords if str(item).strip()]


def _copy_library_blocked_keywords(rules: Dict[str, Any]) -> List[str]:
    keywords = rules.get("copy_library", {}).get("blocked_keywords") or []
    return [str(item).strip() for item in keywords if str(item).strip()]


def _stage_rule_for_platform(rules: Dict[str, Any], platform: str, active_stage: str) -> Dict[str, Any]:
    rule_sets = rules.get("rule_sets") or {}
    return (
        rule_sets.get(f"{platform}_{active_stage}")
        or rule_sets.get(f"{platform}_1_3")
        or rules
    )


def _parse_clock_minutes(value: Any) -> Optional[int]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        hour_text, minute_text = text.split(":", 1)
        hour = int(hour_text)
        minute = int(minute_text)
    except Exception:
        return None
    if hour == 24 and minute == 0:
        return 24 * 60
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        return None
    return hour * 60 + minute


def _minute_in_window(minute_of_day: int, start: int, end: int) -> bool:
    if start == end:
        return True
    if start < end:
        return start <= minute_of_day < end
    return minute_of_day >= start or minute_of_day < end


def _window_active(windows: Any, minute_of_day: int, *, default: bool) -> bool:
    if not isinstance(windows, list) or not windows:
        return default
    matched = False
    for item in windows:
        if not isinstance(item, dict):
            continue
        start = _parse_clock_minutes(item.get("start"))
        end = _parse_clock_minutes(item.get("end"))
        if start is None or end is None:
            continue
        if _minute_in_window(minute_of_day, start, end):
            matched = True
            break
    return matched


def _runtime_block_reason(rules: Dict[str, Any], platform: str, active_stage: str) -> str:
    stage_rule = _stage_rule_for_platform(rules, platform, active_stage)
    runtime = stage_rule.get("runtime") or rules.get("runtime") or {}
    now_dt = datetime.now(BEIJING_TZ)
    minute_of_day = now_dt.hour * 60 + now_dt.minute
    if _window_active(runtime.get("forbidden_windows"), minute_of_day, default=False):
        return "当前处于禁止运行时段"
    if not _window_active(runtime.get("allowed_windows"), minute_of_day, default=True):
        return "当前不在允许运行时段"
    return ""


def _record_day(value: Any) -> str:
    text = str(value or "")
    return text[:10] if len(text) >= 10 else ""


def _daily_used_minutes(store: Dict[str, Any], account_id: str, *, exclude_record_id: str = "") -> int:
    today = datetime.now(BEIJING_TZ).date().isoformat()
    used = 0
    for record in store.get("records", []):
        if exclude_record_id and record.get("id") == exclude_record_id:
            continue
        if str(record.get("account_id") or "") != account_id:
            continue
        if record.get("status") not in {"queued", "running", "finished"}:
            continue
        day = _record_day(record.get("started_at") or record.get("created_at"))
        if day != today:
            continue
        used += max(0, _safe_int(record.get("planned_minutes"), 0))
    return used


def _daily_limit_block_reason(
    store: Dict[str, Any],
    rules: Dict[str, Any],
    platform: str,
    active_stage: str,
    account_id: str,
    planned_minutes: int,
    *,
    exclude_record_id: str = "",
) -> str:
    stage_rule = _stage_rule_for_platform(rules, platform, active_stage)
    runtime = stage_rule.get("runtime") or rules.get("runtime") or {}
    max_daily_minutes = _safe_int(runtime.get("max_daily_minutes"), 0)
    if max_daily_minutes <= 0:
        return ""
    used = _daily_used_minutes(store, account_id, exclude_record_id=exclude_record_id)
    if used + planned_minutes > max_daily_minutes:
        return f"今日该账号已使用 {used} 分钟，超过每日最多 {max_daily_minutes} 分钟限制"
    return ""


def _validate_record_can_start(
    store: Dict[str, Any],
    persona: Dict[str, Any],
    *,
    platform: str,
    active_stage: str,
    account_id: str,
    planned_minutes: int,
    exclude_record_id: str = "",
) -> str:
    rules = _public_persona(persona)["rules"]
    reason = _runtime_block_reason(rules, platform, active_stage)
    if reason:
        return reason
    return _daily_limit_block_reason(
        store,
        rules,
        platform,
        active_stage,
        account_id,
        planned_minutes,
        exclude_record_id=exclude_record_id,
    )


async def _page_contains_blocked_keyword(page: Any, rules: Dict[str, Any]) -> str:
    keywords = _copy_library_blocked_keywords(rules)
    if not keywords:
        return ""
    try:
        page_text = str(await page.evaluate(
            """() => {
                const texts = [];
                const seen = new Set();
                const viewportWidth = window.innerWidth || 1280;
                const viewportHeight = window.innerHeight || 720;

                const isVisible = (el) => {
                    if (!el || el === document.body || el === document.documentElement) return false;
                    const style = window.getComputedStyle(el);
                    if (!style || style.display === "none" || style.visibility === "hidden" || Number(style.opacity || 1) === 0) return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0 &&
                        rect.bottom > 0 && rect.right > 0 &&
                        rect.top < viewportHeight && rect.left < viewportWidth;
                };

                const addText = (el) => {
                    if (!isVisible(el) || seen.has(el)) return;
                    seen.add(el);
                    const text = (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                    if (text.length >= 2 && text.length <= 3000) texts.push(text);
                };

                const video = document.querySelector("video");
                if (video) {
                    let node = video.parentElement;
                    for (let depth = 0; node && depth < 8; depth += 1, node = node.parentElement) {
                        addText(node);
                    }
                }

                if (texts.length === 0) {
                    const candidates = Array.from(document.querySelectorAll(
                        "h1,h2,h3,p,span,a,[class*='title'],[class*='desc'],[class*='caption'],[data-e2e*='title'],[data-e2e*='desc']"
                    ));
                    for (const el of candidates) {
                        if (texts.length >= 80) break;
                        addText(el);
                    }
                }

                return texts.join("\\n").slice(0, 12000);
            }"""
        ) or "").lower()
    except Exception:
        return ""
    for keyword in keywords:
        if keyword.lower() in page_text:
            return keyword
    return ""


async def _nudge_search_results(page: Any) -> None:
    """Short scroll used only to load more result cards, not as a viewing action."""
    try:
        await page.mouse.wheel(0, random.randint(550, 950))
    except Exception:
        pass
    await _human_delay(page, 900, 1800)


async def _click_first(page: Any, selectors: List[str], *, timeout: int = 1200) -> bool:
    for selector in selectors:
        try:
            locator = page.locator(selector)
            count = await locator.count()
            if count <= 0:
                continue
            for index in range(min(count, 6)):
                target = locator.nth(index)
                try:
                    await target.wait_for(state="visible", timeout=timeout)
                    await target.click(timeout=timeout)
                    return True
                except Exception:
                    continue
        except Exception:
            continue
    return False


async def _fill_first(page: Any, selectors: List[str], text: str, *, timeout: int = 1200) -> bool:
    for selector in selectors:
        try:
            locator = page.locator(selector)
            count = await locator.count()
            if count <= 0:
                continue
            for index in range(min(count, 6)):
                target = locator.nth(index)
                try:
                    await target.wait_for(state="visible", timeout=timeout)
                    await target.fill(text, timeout=timeout)
                    return True
                except Exception:
                    try:
                        await target.click(timeout=timeout)
                        await _human_delay(page, 250, 900)
                        await page.keyboard.type(text, delay=_typing_delay())
                        return True
                    except Exception:
                        continue
        except Exception:
            continue
    return False


async def _dismiss_douyin_overlays(page: Any) -> None:
    for selector in [
        'button:has-text("我知道了")',
        'button:has-text("知道了")',
        'text=我知道了',
        'text=知道了',
    ]:
        try:
            locator = page.locator(selector)
            count = await locator.count()
            if count <= 0:
                continue
            await _human_delay(page, 150, 700)
            await locator.nth(0).click(timeout=1200)
            await _human_delay(page, 400, 1200)
            return
        except Exception:
            continue


async def _click_viewport_ratio(page: Any, x_ratio: float, y_ratio: float) -> bool:
    try:
        size = page.viewport_size or {"width": 1280, "height": 720}
        await _human_delay(page, 180, 850)
        await page.mouse.click(int(size["width"] * x_ratio), int(size["height"] * y_ratio))
        await _human_delay(page, 450, 1350)
        return True
    except Exception:
        return False


async def _point_state(page: Any, x_ratio: float, y_ratio: float) -> str:
    try:
        size = page.viewport_size or {"width": 1280, "height": 720}
        x = int(size["width"] * x_ratio)
        y = int(size["height"] * y_ratio)
        return await page.evaluate(
            """([x, y]) => {
                let el = document.elementFromPoint(x, y);
                const parts = [];
                for (let i = 0; el && i < 7; i += 1, el = el.parentElement) {
                    parts.push([
                        el.tagName,
                        el.getAttribute("class") || "",
                        el.getAttribute("aria-label") || "",
                        el.getAttribute("title") || "",
                        (el.innerText || el.textContent || "").trim().slice(0, 80)
                    ].join("|"));
                }
                return parts.join("\\n");
            }""",
            [x, y],
        )
    except Exception:
        return ""


async def _click_ratio_and_confirm(page: Any, x_ratio: float, y_ratio: float) -> bool:
    before = await _point_state(page, x_ratio, y_ratio)
    clicked = await _click_viewport_ratio(page, x_ratio, y_ratio)
    if not clicked:
        return False
    await _human_delay(page, 700, 1600)
    after = await _point_state(page, x_ratio, y_ratio)
    return bool(after and after != before)


async def _action_already_active(page: Any, action: str, x_ratio: float, y_ratio: float) -> bool:
    if action not in {"like", "favorite"}:
        return False
    try:
        size = page.viewport_size or {"width": 1280, "height": 720}
        x = int(size["width"] * x_ratio)
        y = int(size["height"] * y_ratio)
        return bool(await page.evaluate(
            """([x, y, action]) => {
                let element = document.elementFromPoint(x, y);
                let svg = null;
                if (element && element.tagName && element.tagName.toLowerCase() === "svg") {
                    svg = element;
                } else if (element && element.ownerSVGElement) {
                    svg = element.ownerSVGElement;
                } else {
                    for (let depth = 0; element && depth < 4; depth += 1, element = element.parentElement) {
                        if (element.querySelector) {
                            svg = element.querySelector("svg");
                            if (svg) {
                                break;
                            }
                        }
                    }
                }
                if (!svg) {
                    return false;
                }
                const fragments = [];
                for (const node of [svg, ...Array.from(svg.querySelectorAll("path, polygon, use"))]) {
                    const style = window.getComputedStyle(node);
                    fragments.push([
                        style.color || "",
                        style.fill || "",
                        style.stroke || "",
                        node.getAttribute("fill") || "",
                        node.getAttribute("stroke") || "",
                        node.getAttribute("class") || ""
                    ].join(" "));
                }
                const text = fragments.join(" ");
                const red = /254,\\s*44,\\s*85|255,\\s*44,\\s*85|#fe2c55|#ff2c55|rgb\\(255,\\s*0,\\s*80\\)/i.test(text);
                const yellow = /255,\\s*196|255,\\s*197|250,\\s*206|#ffc400|#ffc300|rgb\\(255,\\s*196/i.test(text);
                return action === "like" ? red : yellow;
            }""",
            [x, y, action],
        ))
    except Exception:
        return False


async def _comment_panel_open(page: Any) -> bool:
    try:
        return bool(await page.evaluate(
            """() => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const visible = (element) => {
                    const style = window.getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== "none" && style.visibility !== "hidden" &&
                        Number(style.opacity || 1) > 0 && rect.width > 12 && rect.height > 12 &&
                        rect.bottom > 0 && rect.right > 0 && rect.top < height && rect.left < width;
                };
                const editor = Array.from(document.querySelectorAll([
                    '[data-e2e="comment-input"] textarea',
                    '[data-e2e="comment-input"] input',
                    '[data-e2e="comment-input"] [contenteditable="true"]',
                    '[data-e2e="comment-input"][contenteditable="true"]',
                    '[data-e2e="comment-input"][role="textbox"]',
                    '.public-DraftEditor-content[contenteditable="true"]',
                    '.comment-input-inner-container [contenteditable="true"]',
                    'input[placeholder*="评论"]',
                    'textarea[placeholder*="评论"]',
                    '[contenteditable="true"][data-placeholder*="评论"]',
                    '[contenteditable="true"][aria-label*="评论"]'
                ].join(","))).some(visible);
                if (editor) return true;
                return Array.from(document.querySelectorAll("aside, section, div")).some((element) => {
                    if (!visible(element)) return false;
                    const rect = element.getBoundingClientRect();
                    if (rect.width < 240 || rect.height < 180 || rect.left < width * 0.45) return false;
                    const text = (element.innerText || element.textContent || "").trim();
                    return text.includes("全部评论") || text.includes("留下你的精彩评论吧") ||
                        text.includes("发一条友好的评论");
                });
            }"""
        ))
    except Exception:
        return False


async def _find_douyin_comment_trigger(page: Any) -> Optional[Any]:
    selectors = (
        'button[aria-label*="评论"]',
        '[role="button"][aria-label*="评论"]',
        '[title*="评论"]',
        '[data-e2e*="comment"]',
        '[data-testid*="comment"]',
        '[class*="YwBJNLMd"]',
        '[class*="PUzNBYEi"]',
        '[class*="dbT9NXlC"]',
        'svg',
        'button',
        '[role="button"]',
    )
    comment_markers = ACTION_MARKERS.get("comment") or []
    for selector in selectors:
        try:
            candidates = page.locator(selector)
            for index in range(min(await candidates.count(), 120)):
                candidate = candidates.nth(index)
                if not await candidate.is_visible():
                    continue
                box = await candidate.bounding_box()
                if not box or box.get("width", 0) < 8 or box.get("height", 0) < 8:
                    continue
                attributes = " ".join(
                    str(await candidate.get_attribute(name) or "")
                    for name in ("aria-label", "title", "class", "data-e2e", "data-testid")
                )
                try:
                    visible_text = str(await candidate.inner_text() or "").strip()
                except Exception:
                    visible_text = ""
                description = f"{attributes} {visible_text}"
                if re.search(r"comment|评论", description, re.IGNORECASE) or any(
                    marker in description for marker in comment_markers
                ):
                    return candidate
        except Exception:
            continue
    return None


ACTION_MARKERS: Dict[str, List[str]] = {
    "like": ["S_2Ks3ov", "Np1soFLz", "SrsmYBkS"],
    "comment": ["YwBJNLMd", "PUzNBYEi", "dbT9NXlC"],
    "favorite": ["_qEjkVmT", "X1YgncwG", "LsnZUVGg", "X4s4PuNV"],
}


WARMUP_LAYOUT_PROFILES: Dict[str, Dict[str, float]] = {
    "compact": {
        "max_width": 1400,
        "action_rail_min_ratio": 0.82,
        "comment_region_min_ratio": 0.50,
    },
    "standard": {
        "max_width": 1800,
        "action_rail_min_ratio": 0.86,
        "comment_region_min_ratio": 0.54,
    },
    "large": {
        "max_width": 2300,
        "action_rail_min_ratio": 0.89,
        "comment_region_min_ratio": 0.57,
    },
    "wide": {
        "max_width": float("inf"),
        "action_rail_min_ratio": 0.91,
        "comment_region_min_ratio": 0.59,
    },
}


def _warmup_layout_profile(width: Any, height: Any = 720) -> Dict[str, float | str]:
    """Choose action geometry from the effective browser viewport, not the OS screen."""
    try:
        normalized_width = max(1, int(float(width)))
    except (TypeError, ValueError):
        normalized_width = 1280
    try:
        normalized_height = max(1, int(float(height)))
    except (TypeError, ValueError):
        normalized_height = 720

    for name in ("compact", "standard", "large", "wide"):
        profile = WARMUP_LAYOUT_PROFILES[name]
        if normalized_width <= profile["max_width"]:
            return {
                "name": name,
                "width": float(normalized_width),
                "height": float(normalized_height),
                "action_rail_min_ratio": profile["action_rail_min_ratio"],
                "comment_region_min_ratio": profile["comment_region_min_ratio"],
            }
    return {"name": "standard", "width": 1280.0, "height": 720.0, "action_rail_min_ratio": 0.86, "comment_region_min_ratio": 0.54}


async def _fallback_action_point(page: Any, action: str) -> Dict[str, float]:
    try:
        point = await page.evaluate(
            """(action) => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const bodyText = document.body.innerText || "";
                const panelOpen = bodyText.includes("全部评论") || bodyText.includes("留下你的精彩评论吧");
                const actionRailMin = width <= 1400 ? 0.82 : width <= 1800 ? 0.86 : width <= 2300 ? 0.89 : 0.91;
                let x = width - 42;
                if (panelOpen) {
                    const panels = Array.from(document.querySelectorAll("div, aside, section"))
                        .map((element) => ({ element, rect: element.getBoundingClientRect(), text: element.innerText || element.textContent || "" }))
                        .filter((item) => item.rect.width > 240 && item.rect.height > height * 0.55 &&
                            item.rect.left > width * 0.50 &&
                            (item.text.includes("全部评论") || item.text.includes("留下你的精彩评论吧") || item.text.includes("TA的作品")));
                    panels.sort((a, b) => a.rect.left - b.rect.left);
                    if (panels[0]) {
                        x = panels[0].rect.left - 38;
                    } else {
                        x = width * (actionRailMin + 0.02);
                    }
                }
                const ratios = {
                    follow: 0.515,
                    like: 0.595,
                    comment: 0.690,
                    favorite: 0.780,
                    share: 0.875
                };
                return {
                    x: Math.max(0.05, Math.min(0.985, x / width)),
                    y: ratios[action] || ratios.comment
                };
            }""",
            action,
        )
        if isinstance(point, dict) and point.get("x") is not None and point.get("y") is not None:
            return {"x": float(point["x"]), "y": float(point["y"])}
    except Exception:
        pass
    y_ratios = {"follow": 0.515, "like": 0.595, "comment": 0.690, "favorite": 0.780}
    return {"x": 0.968, "y": y_ratios.get(action, 0.690)}


async def _find_douyin_action_rail_point(page: Any, action: str) -> Optional[Dict[str, float]]:
    if action not in {"like", "comment", "favorite", "share"}:
        return None
    try:
        point = await page.evaluate(
            """(action) => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const actionRailMin = width <= 1400 ? 0.82 : width <= 1800 ? 0.86 : width <= 2300 ? 0.89 : 0.91;
                const rows = [];
                const seenY = [];
                for (const svg of document.querySelectorAll('svg')) {
                    const iconRect = svg.getBoundingClientRect();
                    const x = iconRect.left + iconRect.width / 2;
                    const y = iconRect.top + iconRect.height / 2;
                    if (iconRect.width < 16 || iconRect.height < 16 ||
                        iconRect.width > 72 || iconRect.height > 72 ||
                        x < width * actionRailMin || y < height * 0.38 || y > height * 0.96) {
                        continue;
                    }
                    let owner = svg.parentElement;
                    let picked = null;
                    for (let depth = 0; owner && depth < 7; depth += 1, owner = owner.parentElement) {
                        const rect = owner.getBoundingClientRect();
                        const text = (owner.innerText || owner.textContent || '').trim();
                        if (rect.width >= 24 && rect.width <= 150 &&
                            rect.height >= 34 && rect.height <= 150 && /[0-9]/.test(text)) {
                            picked = {
                                x: rect.left + rect.width / 2,
                                y: iconRect.top + iconRect.height / 2,
                                text
                            };
                            break;
                        }
                    }
                    if (!picked || seenY.some((knownY) => Math.abs(knownY - picked.y) < 10)) {
                        continue;
                    }
                    seenY.push(picked.y);
                    rows.push(picked);
                }
                rows.sort((a, b) => a.y - b.y);
                const index = { like: 0, comment: 1, favorite: 2, share: 3 }[action];
                const picked = rows[index];
                if (!picked) {
                    return null;
                }
                return {
                    xRatio: Math.max(0.05, Math.min(0.995, picked.x / width)),
                    yRatio: Math.max(0.05, Math.min(0.98, picked.y / height)),
                    rowCount: rows.length
                };
            }""",
            action,
        )
        if isinstance(point, dict) and point.get("xRatio") is not None and point.get("yRatio") is not None:
            return {"x": float(point["xRatio"]), "y": float(point["yRatio"])}
    except Exception:
        pass
    return None


async def _find_douyin_bottom_interaction_point(page: Any, action: str) -> Optional[Dict[str, float]]:
    """Find the video interaction row used by the current Douyin web layout.

    On the current page the like/comment/favorite/share controls are below the
    video and to the left of the recommendation column. They are not part of
    the right-side action rail used by some older layouts.
    """
    if action != "comment":
        return None
    try:
        point = await page.evaluate(
            """(action) => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const visible = (element) => {
                    const style = window.getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        Number(style.opacity || 1) > 0 && rect.width >= 8 && rect.height >= 8 &&
                        rect.right > 0 && rect.left < width && rect.bottom > height * 0.72 &&
                        rect.top < height;
                };
                const candidates = [];
                const seen = new Set();
                for (const icon of document.querySelectorAll('svg')) {
                    if (!visible(icon)) continue;
                    const iconRect = icon.getBoundingClientRect();
                    if (iconRect.width > 48 || iconRect.height > 48) continue;
                    const iconX = iconRect.left + iconRect.width / 2;
                    const iconY = iconRect.top + iconRect.height / 2;
                    if (iconX < width * 0.06 || iconX > width * 0.78) continue;

                    let owner = icon.closest('button, [role="button"], a') || icon.parentElement;
                    let picked = null;
                    for (let depth = 0; owner && depth < 7; depth += 1, owner = owner.parentElement) {
                        if (!visible(owner)) continue;
                        const rect = owner.getBoundingClientRect();
                        const text = (owner.innerText || owner.textContent || '').replace(/\\s+/g, ' ').trim();
                        const centerY = rect.top + rect.height / 2;
                        if (rect.width < 28 || rect.width > 190 || rect.height < 20 || rect.height > 90 ||
                            Math.abs(centerY - iconY) > 42 || !/\\d/.test(text)) {
                            continue;
                        }
                        picked = { rect, text };
                    }
                    if (!picked) continue;
                    const key = `${Math.round(picked.rect.left)}:${Math.round(picked.rect.top)}:${Math.round(picked.rect.width)}`;
                    if (seen.has(key)) continue;
                    seen.add(key);
                    candidates.push({
                        x: iconX,
                        y: iconY,
                        left: picked.rect.left,
                        top: picked.rect.top,
                        text: picked.text
                    });
                }

                if (candidates.length < 2) return null;
                const rows = [];
                for (const candidate of candidates) {
                    let row = rows.find((item) => Math.abs(item.y - candidate.y) <= 30);
                    if (!row) {
                        row = { y: candidate.y, items: [] };
                        rows.push(row);
                    }
                    row.items.push(candidate);
                    row.y = row.items.reduce((sum, item) => sum + item.y, 0) / row.items.length;
                }
                rows.sort((a, b) =>
                    b.items.length - a.items.length ||
                    Math.abs(a.y - height * 0.90) - Math.abs(b.y - height * 0.90)
                );
                const row = rows[0];
                if (!row || row.items.length < 2) return null;
                row.items.sort((a, b) => a.x - b.x);
                const item = row.items[1];
                if (!item) return null;
                return {
                    xRatio: Math.max(0.02, Math.min(0.98, item.x / width)),
                    yRatio: Math.max(0.05, Math.min(0.98, item.y / height)),
                    rowCount: row.items.length
                };
            }""",
            action,
        )
        if isinstance(point, dict) and point.get("xRatio") is not None and point.get("yRatio") is not None:
            return {"x": float(point["xRatio"]), "y": float(point["yRatio"])}
    except Exception:
        pass
    return None


async def _find_action_point(page: Any, action: str) -> Optional[Dict[str, float]]:
    if action == "follow":
        return await _find_follow_plus_point(page)
    bottom_point = await _find_douyin_bottom_interaction_point(page, action)
    if bottom_point:
        return bottom_point
    rail_point = await _find_douyin_action_rail_point(page, action)
    if rail_point:
        return rail_point
    if action == "favorite":
        return await _find_favorite_star_point(page)
    markers = ACTION_MARKERS.get(action) or []
    if not markers:
        return None
    try:
        point = await page.evaluate(
            """([action, markers]) => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const minX = action === "comment" ? width * 0.05 : width * 0.45;
                const actionMaxX = width * 0.995;
                const maxY = action === "comment" ? height * 0.99 : height * 0.92;

                const isVisibleRect = (rect) => rect &&
                    rect.width >= 4 && rect.height >= 4 &&
                    rect.right >= minX && rect.left <= actionMaxX &&
                        rect.bottom >= height * 0.18 && rect.top <= maxY;

                const describeChain = (element) => {
                    const parts = [];
                    let node = element;
                    for (let depth = 0; node && depth < 7; depth += 1, node = node.parentElement) {
                        parts.push([
                            node.tagName || "",
                            node.getAttribute("class") || "",
                            node.getAttribute("aria-label") || "",
                            node.getAttribute("title") || "",
                            (node.innerText || node.textContent || "").trim().slice(0, 80)
                        ].join("|"));
                    }
                    return parts.join("\\n");
                };

                const matches = (text) => markers.some((marker) => text.includes(marker));
                const candidates = [];
                for (const element of document.querySelectorAll("svg, path, span, div, button, [role='button']")) {
                    const text = describeChain(element);
                    if (!matches(text)) {
                        continue;
                    }
                    let owner = element;
                    let bestRect = null;
                    for (let depth = 0; owner && depth < 6; depth += 1, owner = owner.parentElement) {
                        const rect = owner.getBoundingClientRect();
                        if (isVisibleRect(rect)) {
                            bestRect = rect;
                        }
                    }
                    if (!bestRect || bestRect.width > width * 0.35 || bestRect.height > height * 0.35) {
                        const rect = element.getBoundingClientRect();
                        if (!isVisibleRect(rect)) {
                            continue;
                        }
                        bestRect = rect;
                    }
                    const x = Math.max(0, Math.min(width - 1, bestRect.left + bestRect.width / 2));
                    const y = Math.max(0, Math.min(height - 1, bestRect.top + bestRect.height / 2));
                    if (document.elementFromPoint(x, y)) {
                        candidates.push({ x, y, width: bestRect.width, height: bestRect.height });
                    }
                }

                candidates.sort((a, b) => {
                    const areaA = a.width * a.height;
                    const areaB = b.width * b.height;
                    const rightBias = b.x - a.x;
                    return areaA - areaB || rightBias;
                });
                const picked = candidates[0];
                if (!picked) {
                    return null;
                }
                return { xRatio: picked.x / width, yRatio: picked.y / height };
            }""",
            [action, markers],
        )
        if isinstance(point, dict) and point.get("xRatio") is not None and point.get("yRatio") is not None:
            return {"x": float(point["xRatio"]), "y": float(point["yRatio"])}
    except Exception:
        pass
    return None


async def _find_follow_plus_point(page: Any) -> Optional[Dict[str, float]]:
    fallback = await _fallback_action_point(page, "follow")
    try:
        point = await page.evaluate(
            """(fallback) => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const targetX = fallback.x * width;
                const targetY = fallback.y * height;
                const minX = targetX - 34;
                const maxX = targetX + 34;
                const minY = targetY - 28;
                const maxY = targetY + 28;
                const candidates = [];
                for (const element of document.querySelectorAll("div, span, button, svg, path")) {
                    const rect = element.getBoundingClientRect();
                    if (!rect || rect.width < 8 || rect.height < 8 || rect.width > 38 || rect.height > 38) {
                        continue;
                    }
                    const x = rect.left + rect.width / 2;
                    const y = rect.top + rect.height / 2;
                    if (x < minX || x > maxX || y < minY || y > maxY) {
                        continue;
                    }
                    const style = window.getComputedStyle(element);
                    const colorText = [
                        style.backgroundColor || "",
                        style.color || "",
                        style.fill || "",
                        element.getAttribute("fill") || "",
                        element.getAttribute("class") || "",
                        element.textContent || ""
                    ].join(" ");
                    const looksRed = /254,\\s*44,\\s*85|255,\\s*44,\\s*85|#fe2c55|#ff2c55|rgb\\(255,\\s*0,\\s*80\\)/i.test(colorText);
                    if (looksRed) {
                        candidates.push({ x, y, width: rect.width, height: rect.height });
                    }
                }
                candidates.sort((a, b) => {
                    const lineA = Math.abs(a.y - targetY);
                    const lineB = Math.abs(b.y - targetY);
                    return lineA - lineB || b.x - a.x;
                });
                const picked = candidates[0];
                if (picked) {
                    return { xRatio: picked.x / width, yRatio: picked.y / height };
                }

                let probe = document.elementFromPoint(targetX, targetY);
                const fragments = [];
                for (let depth = 0; probe && depth < 6; depth += 1, probe = probe.parentElement) {
                    const style = window.getComputedStyle(probe);
                    fragments.push([
                        style.backgroundColor || "",
                        style.color || "",
                        style.fill || "",
                        probe.getAttribute("fill") || "",
                        probe.getAttribute("class") || "",
                        probe.textContent || "",
                        Array.from(probe.querySelectorAll("path")).map((path) => path.getAttribute("d") || "").join(" ")
                    ].join(" "));
                }
                const text = fragments.join(" ");
                const hasRed = /254,\\s*44,\\s*85|255,\\s*44,\\s*85|#fe2c55|#ff2c55|rgb\\(255,\\s*0,\\s*80\\)/i.test(text);
                if (!hasRed) {
                    return null;
                }
                return { xRatio: fallback.x, yRatio: fallback.y };
            }""",
            fallback,
        )
        if isinstance(point, dict) and point.get("xRatio") is not None and point.get("yRatio") is not None:
            return {"x": float(point["xRatio"]), "y": float(point["yRatio"])}
    except Exception:
        return None
    return None


async def _find_favorite_star_point(page: Any) -> Optional[Dict[str, float]]:
    return await _fallback_action_point(page, "favorite")


async def _click_action_and_confirm(page: Any, action: str, fallback_y_ratio: float) -> bool:
    point = await _find_action_point(page, action)
    if action == "follow" and not point:
        return False
    if not point:
        point = await _fallback_action_point(page, action)
    x_ratio = point["x"]
    y_ratio = point["y"] if point else fallback_y_ratio
    if await _action_already_active(page, action, x_ratio, y_ratio):
        return False
    return await _click_ratio_and_confirm(page, x_ratio, y_ratio)


async def _open_comment_panel(page: Any, record_id: str = "") -> bool:
    if await _comment_panel_open(page):
        return True

    # Current Douyin places the comment icon in the bottom interaction row,
    # while older layouts expose a right-side action rail. Try the detected
    # point first so a generic SVG cannot be mistaken for the comment trigger.
    point = await _find_action_point(page, "comment")
    _log_douyin_comment_stage(record_id, "comment_point_found", found=bool(point), point=point or {})
    if point:
        clicked = await _click_viewport_ratio(page, point["x"], point["y"])
        _log_douyin_comment_stage(record_id, "comment_click_sent", clicked=clicked)
        if clicked:
            for _ in range(10):
                if await _comment_panel_open(page):
                    return True
                await page.wait_for_timeout(500)

    trigger = await _find_douyin_comment_trigger(page)
    _log_douyin_comment_stage(record_id, "comment_trigger_found", found=bool(trigger))
    if trigger is not None:
        try:
            await trigger.click()
            await _human_delay(page, 700, 1800)
            if await _comment_panel_open(page):
                return True
        except Exception as exc:
            logger.warning(
                f"[AccountWarmup] Douyin comment trigger click failed record={record_id}: {exc}"
            )

    if await _click_action_and_confirm(page, "comment", 0.585):
        await _human_delay(page, 700, 1800)
    else:
        fallback_point = await _fallback_action_point(page, "comment")
        _log_douyin_comment_stage(record_id, "comment_fallback_point", point=fallback_point)
        clicked = await _click_viewport_ratio(page, fallback_point["x"], fallback_point["y"])
        _log_douyin_comment_stage(record_id, "comment_fallback_click_sent", clicked=clicked)
        await _human_delay(page, 700, 1800)
    return await _comment_panel_open(page)


def _extract_douyin_aweme_id(*values: Any) -> str:
    for value in values:
        candidate = unquote(str(value or ""))
        match = re.search(r"/video/(\d+)", candidate)
        if not match:
            match = re.search(r"/note/(\d+)", candidate)
        if not match:
            match = re.search(r"(?:[?&]|^)modal_id=(\d+)", candidate)
        if match:
            return match.group(1)
    return ""


async def _current_douyin_aweme_id(page: Any) -> str:
    page_url = str(getattr(page, "url", "") or "")
    aweme_id = _extract_douyin_aweme_id(page_url)
    if aweme_id:
        return aweme_id
    try:
        candidates = await page.evaluate(
            """() => {
                const urls = [
                    location.href,
                    document.querySelector('link[rel="canonical"]')?.href || ''
                ];
                const visibleVideos = Array.from(document.querySelectorAll('video'))
                    .map((video) => ({ video, rect: video.getBoundingClientRect() }))
                    .filter(({ rect }) => rect.width > 80 && rect.height > 120 && rect.bottom > 0 && rect.right > 0)
                    .sort((a, b) => (b.rect.width * b.rect.height) - (a.rect.width * a.rect.height));
                let node = visibleVideos[0]?.video?.parentElement;
                for (let depth = 0; node && depth < 10; depth += 1, node = node.parentElement) {
                    const link = node.matches?.('a[href*="/video/"], a[href*="modal_id="]')
                        ? node
                        : node.querySelector?.('a[href*="/video/"], a[href*="modal_id="]');
                    if (link?.href) {
                        urls.push(link.href);
                        break;
                    }
                }
                return urls;
            }"""
        )
        if isinstance(candidates, list):
            return _extract_douyin_aweme_id(*candidates)
    except Exception:
        pass
    return ""


def _parse_douyin_comment_publish_request(request: Any) -> Dict[str, str]:
    try:
        raw_post_data = getattr(request, "post_data", "")
        if callable(raw_post_data):
            raw_post_data = raw_post_data()
        raw_post_data = str(raw_post_data or "")
        if raw_post_data.startswith("{"):
            payload = json.loads(raw_post_data)
            if isinstance(payload, dict):
                return {
                    "aweme_id": str(payload.get("aweme_id") or ""),
                    "text": str(payload.get("text") or ""),
                    "reply_id": str(payload.get("reply_id") or ""),
                    "reply_to_reply_id": str(payload.get("reply_to_reply_id") or ""),
                }
        form = parse_qs(raw_post_data, keep_blank_values=True)
    except Exception:
        return {}
    return {
        "aweme_id": str((form.get("aweme_id") or [""])[0]),
        "text": str((form.get("text") or [""])[0]),
        "reply_id": str((form.get("reply_id") or [""])[0]),
        "reply_to_reply_id": str((form.get("reply_to_reply_id") or [""])[0]),
    }


def _is_douyin_comment_publish_response(response: Any) -> bool:
    try:
        request = response.request
        if str(request.method or "").upper() != "POST":
            return False
        path = urlparse(str(response.url or "")).path.rstrip("/")
        return path.endswith("/comment/publish")
    except Exception:
        return False


def _matches_douyin_comment_publish_response(
    response: Any,
    *,
    expected_aweme_id: str,
    expected_text: str,
) -> bool:
    try:
        request = response.request
        if str(request.method or "").upper() != "POST":
            return False
        path = urlparse(str(response.url or "")).path.rstrip("/")
        if path != "/aweme/v1/web/comment/publish":
            return False
        request_data = _parse_douyin_comment_publish_request(request)
        if request_data.get("text") != expected_text:
            return False
        request_aweme_id = request_data.get("aweme_id") or ""
        # A task with a known target video must never accept a publish response
        # that omits the video ID. That would allow another visible video to be
        # associated with this comment after the UI changes.
        if expected_aweme_id:
            return request_aweme_id == expected_aweme_id
        return bool(request_aweme_id)
    except Exception:
        return False


async def _douyin_comment_publish_ui_confirmed(page: Any) -> bool:
    """Detect the short-lived success feedback shown after a comment publish."""
    try:
        return bool(await page.evaluate(
            """() => {
                const visible = (element) => {
                    if (!element) return false;
                    const style = window.getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        Number(style.opacity || 1) > 0 && rect.width > 0 && rect.height > 0;
                };
                return Array.from(document.querySelectorAll(
                    '[role="alert"], [role="status"], [class*="toast"], [class*="Toast"], [class*="message"], [class*="Message"], body *'
                ))
                    .filter(visible)
                    .map((element) => (element.innerText || element.textContent || '').trim())
                    .filter(Boolean)
                    .some((value) => /^(评论)?已发布$|评论发布成功|评论成功/.test(value));
            }"""
        ))
    except Exception:
        return False


async def _wait_for_douyin_comment_publish_response(
    responses: List[Any],
    response_event: asyncio.Event,
    start_index: int,
    timeout_ms: int,
) -> List[Any]:
    """Wait for at least one publish response captured after ``start_index``."""
    deadline = time.monotonic() + max(1, int(timeout_ms)) / 1000
    while len(responses) <= start_index:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError("等待抖音评论最终发布响应超时")
        response_event.clear()
        if len(responses) > start_index:
            break
        try:
            await asyncio.wait_for(response_event.wait(), timeout=remaining)
        except asyncio.TimeoutError:
            raise asyncio.TimeoutError("等待抖音评论最终发布响应超时")
    return responses[start_index:]


def _log_douyin_comment_stage(record_id: str, stage: str, **details: Any) -> None:
    suffix = " ".join(f"{key}={value}" for key, value in details.items())
    logger.info(
        f"[AccountWarmup] Douyin comment stage record={record_id} stage={stage}"
        f"{f' {suffix}' if suffix else ''}"
    )


async def _find_douyin_comment_editor(page: Any) -> Optional[Any]:
    selectors = (
        '[data-e2e="comment-input"] textarea',
        '[data-e2e="comment-input"] input',
        '[data-e2e="comment-input"] [contenteditable="true"]',
        '[data-e2e="comment-input"][contenteditable="true"]',
        '[data-e2e="comment-input"][role="textbox"]',
        '[data-testid*="comment-input"] textarea',
        '[data-testid*="comment-input"] input',
        '[data-testid*="comment-input"] [contenteditable="true"]',
        '[data-testid*="comment-input"][contenteditable="true"]',
        '[data-testid*="comment-input"][role="textbox"]',
        '.public-DraftEditor-content[contenteditable="true"]',
        '.comment-input-inner-container [contenteditable="true"]',
        '.comment-input textarea',
        '.comment-input input',
        '.comment-input [contenteditable="true"]',
        'textarea[placeholder*="评论"]',
        'input[placeholder*="评论"]',
        '[contenteditable="true"][data-placeholder*="评论"]',
        '[contenteditable="true"][aria-label*="评论"]',
        '[role="textbox"]',
        '[contenteditable]',
        ':focus',
    )
    viewport = page.viewport_size or {"width": 1280, "height": 720}
    comment_region_min_ratio = float(
        _warmup_layout_profile(viewport.get("width"), viewport.get("height"))["comment_region_min_ratio"]
    )
    for selector in selectors:
        try:
            candidates = page.locator(selector)
            for index in range(min(await candidates.count(), 30)):
                candidate = candidates.nth(index)
                if not await candidate.is_visible():
                    continue
                box = await candidate.bounding_box()
                if not box or box.get("width", 0) < 20 or box.get("height", 0) < 12:
                    continue
                if selector in {'[role="textbox"]', '[contenteditable]', ':focus'}:
                    placeholder = " ".join(
                        filter(
                            None,
                            [
                                await candidate.get_attribute("placeholder"),
                                await candidate.get_attribute("data-placeholder"),
                                await candidate.get_attribute("aria-label"),
                            ],
                        )
                    )
                    is_comment_region = (
                        "评论" in placeholder
                        or box.get("x", 0) >= float(viewport.get("width", 1280)) * comment_region_min_ratio
                    )
                    if not is_comment_region:
                        continue
                return candidate
        except Exception:
            continue
    return None


async def _activate_douyin_comment_editor(page: Any) -> bool:
    viewport = page.viewport_size or {"width": 1280, "height": 720}
    comment_region_min_ratio = float(
        _warmup_layout_profile(viewport.get("width"), viewport.get("height"))["comment_region_min_ratio"]
    )
    # Desktop video pages render the comment composer inline below the video.
    # Its region starts on the left, so the usual right-side ratio filter does
    # not apply; click the composer if it is already visible.
    for selector in (
        '.public-DraftEditor-content[contenteditable="true"]',
        '.comment-input-inner-container [contenteditable="true"]',
        '[class*="comment-input"] [contenteditable="true"]',
    ):
        try:
            candidates = page.locator(selector)
            for index in range(min(await candidates.count(), 10)):
                candidate = candidates.nth(index)
                if not await candidate.is_visible():
                    continue
                await candidate.click()
                await _human_delay(page, 250, 700)
                return True
        except Exception:
            continue
    for selector in (
        '[data-e2e="comment-input"] textarea',
        '[data-e2e="comment-input"] input',
        '[data-e2e="comment-input"] [contenteditable="true"]',
        '[data-e2e="comment-input"][contenteditable="true"]',
        '[data-e2e="comment-input"][role="textbox"]',
        '[data-testid*="comment-input"] textarea',
        '[data-testid*="comment-input"] input',
        '[data-testid*="comment-input"] [contenteditable="true"]',
        '[data-testid*="comment-input"][contenteditable="true"]',
        '[data-testid*="comment-input"][role="textbox"]',
    ):
        try:
            candidates = page.locator(selector)
            for index in range(min(await candidates.count(), 10)):
                candidate = candidates.nth(index)
                if not await candidate.is_visible():
                    continue
                box = await candidate.bounding_box()
                if not box or box.get("x", 0) < float(viewport.get("width", 1280)) * comment_region_min_ratio:
                    continue
                await candidate.click()
                await _human_delay(page, 250, 700)
                return True
        except Exception:
            continue

    for text in ("留下你的精彩评论吧", "发一条友好的评论吧", "写下你的评论"):
        try:
            candidates = page.get_by_text(text, exact=True)
            for index in range(min(await candidates.count(), 10)):
                candidate = candidates.nth(index)
                if not await candidate.is_visible():
                    continue
                # The inline desktop composer lives on the left side, so do not
                # require the comment-region ratio for these exact placeholders.
                await candidate.click()
                await _human_delay(page, 250, 700)
                return True
        except Exception:
            continue
    return False


async def _douyin_comment_editor_text(editor: Any) -> str:
    try:
        return str(await editor.evaluate(
            """element => element.isContentEditable
                ? (element.innerText || element.textContent || '')
                : (element.value || '')"""
        ) or "").strip()
    except Exception:
        return ""


async def _fill_douyin_comment_editor(page: Any, editor: Any, text: str) -> bool:
    try:
        await editor.click()
        await editor.fill(text)
    except Exception:
        try:
            await editor.click()
            await page.keyboard.press("Control+A")
            await page.keyboard.type(text, delay=_typing_delay())
        except Exception:
            return False
    return await _douyin_comment_editor_text(editor) == text.strip()


async def _douyin_comment_image_attached(
    page: Any,
    editor_box: Optional[Dict[str, Any]],
    expected_count: int,
) -> bool:
    """Check the composer preview as well as file inputs.

    Douyin can clear the input's FileList after it has copied the image into
    its composer state. In that case ``input.files.length`` becomes zero even
    though the thumbnail is already visible and ready to publish.
    """
    try:
        state = await page.evaluate(
            """([editorBox, expectedCount]) => {
                const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1280;
                const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 720;
                const editorRect = editorBox && Number.isFinite(editorBox.x)
                    ? {
                        left: editorBox.x,
                        top: editorBox.y,
                        right: editorBox.x + editorBox.width,
                        bottom: editorBox.y + editorBox.height
                    }
                    : null;
                const visible = (node) => {
                    if (!node) return false;
                    const style = window.getComputedStyle(node);
                    const rect = node.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        Number(style.opacity || 1) > 0 && rect.width >= 12 && rect.height >= 12 &&
                        rect.right > 0 && rect.bottom > 0 && rect.left < viewportWidth && rect.top < viewportHeight;
                };
                const nearEditor = (node) => {
                    if (!editorRect) return true;
                    const rect = node.getBoundingClientRect();
                    const dx = Math.max(editorRect.left - rect.right, rect.left - editorRect.right, 0);
                    const dy = Math.max(editorRect.top - rect.bottom, rect.top - editorRect.bottom, 0);
                    return dx <= 280 && dy <= 180;
                };
                const fileCount = [...document.querySelectorAll('input[type="file"]')]
                    .reduce((total, input) => total + (input.files ? input.files.length : 0), 0);
                const previewCount = [...document.querySelectorAll(
                    'img, [role="img"], [class*="image-preview"], [class*="upload-preview"], [data-e2e*="image"]'
                )].filter((node) => {
                    if (!visible(node) || !nearEditor(node)) return false;
                    const marker = `${node.getAttribute?.('class') || ''} ${node.getAttribute?.('aria-label') || ''} ${node.getAttribute?.('alt') || ''}`;
                    if (/(头像|avatar|用户|评论列表|comment-item)/i.test(marker)) return false;
                    const src = node.getAttribute?.('src') || '';
                    const background = window.getComputedStyle(node).backgroundImage || '';
                    return Boolean(src || background);
                }).length;
                return {
                    fileCount,
                    previewCount,
                    attached: fileCount >= expectedCount || previewCount >= expectedCount
                };
            }""",
            [editor_box, expected_count],
        )
        return bool(isinstance(state, dict) and state.get("attached"))
    except Exception:
        return False


async def _upload_douyin_comment_images(
    page: Any,
    editor: Any,
    image_paths: Iterable[str | Path],
    *,
    record_id: str = "",
) -> bool:
    """Upload image files through the current Douyin comment composer."""
    paths = [str(path).strip() for path in image_paths if str(path or "").strip()]
    if not paths:
        return True

    image_files = [Path(path).expanduser().resolve() for path in paths]
    missing = [str(path) for path in image_files if not path.is_file()]
    if missing:
        _log_douyin_comment_stage(record_id, "comment_images_missing", paths="|".join(missing))
        return False

    editor_box = None
    try:
        editor_box = await editor.bounding_box()
    except Exception:
        pass
    token = f"synapse-{uuid.uuid4().hex}"
    try:
        found = bool(await page.evaluate(
            """([token, editorBox]) => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const editorRect = editorBox && Number.isFinite(editorBox.x)
                    ? {
                        left: editorBox.x,
                        top: editorBox.y,
                        right: editorBox.x + editorBox.width,
                        bottom: editorBox.y + editorBox.height
                    }
                    : null;
                const distanceScore = (rect) => {
                    if (!editorRect || !rect || !Number.isFinite(rect.x)) return 0;
                    const dx = Math.max(editorRect.left - rect.right, rect.left - editorRect.right, 0);
                    const dy = Math.max(editorRect.top - rect.bottom, rect.top - editorRect.bottom, 0);
                    return Math.max(0, 12 - (dx + dy) / 120);
                };
                const textOf = (node) => {
                    const pieces = [];
                    let current = node;
                    for (let depth = 0; current && depth < 4; depth += 1, current = current.parentElement) {
                        pieces.push(current.getAttribute?.('aria-label') || '');
                        pieces.push(current.getAttribute?.('title') || '');
                        pieces.push(current.innerText || current.textContent || '');
                        pieces.push(current.getAttribute?.('class') || '');
                    }
                    return pieces.join(' ').trim();
                };
                const candidates = [];
                for (const node of document.querySelectorAll('button, [role=\"button\"], [tabindex=\"0\"], label')) {
                    const rect = node.getBoundingClientRect();
                    if (rect.width < 8 || rect.height < 8 || rect.bottom <= 0 || rect.right <= 0 ||
                        rect.top >= height || rect.left >= width) continue;
                    const text = textOf(node);
                    if (!/(图片|照片|相册|上传图片|添加图片)/i.test(text) ||
                        /(发布作品|封面|视频上传|选择视频)/i.test(text)) continue;
                    candidates.push({ node, score: distanceScore(rect) + (/(评论|comment)/i.test(text) ? 8 : 0) });
                }
                candidates.sort((a, b) => b.score - a.score);
                const button = candidates[0]?.node;
                if (button) {
                    button.setAttribute('data-synapse-comment-image-target', token);
                    return true;
                }
                return false;
            }""",
            [token, editor_box],
        ))
    except Exception:
        found = False
    image_button = None
    if found:
        try:
            image_button = page.locator(
                f'[data-synapse-comment-image-target="{token}"]'
            ).first
        except Exception:
            image_button = None

    # Prefer the native chooser because Douyin can create several hidden file
    # inputs and the comment input may only exist after the toolbar is clicked.
    if image_button is not None and callable(getattr(page, "expect_file_chooser", None)):
        try:
            async with page.expect_file_chooser(timeout=5000) as chooser_info:
                await image_button.click()
            file_chooser = await chooser_info.value
            await file_chooser.set_files([str(path) for path in image_files])
            attached = False
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if await _douyin_comment_image_attached(page, editor_box, len(image_files)):
                    attached = True
                    break
                await page.wait_for_timeout(300)
            _log_douyin_comment_stage(
                record_id,
                "comment_images_uploaded",
                method="file_chooser",
                requested=len(image_files),
                selected=len(image_files) if attached else 0,
                success=attached,
            )
            if attached:
                return True
        except Exception as exc:
            _log_douyin_comment_stage(
                record_id,
                "comment_file_chooser_failed",
                error=str(exc)[:500],
            )

    if image_button is not None:
        try:
            await image_button.click()
        except Exception:
            pass

    input_token = f"synapse-{uuid.uuid4().hex}"
    input_found = False
    input_locator = None
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not input_found:
        try:
            input_found = bool(await page.evaluate(
                """([token, editorBox]) => {
                const editorRect = editorBox && Number.isFinite(editorBox.x)
                    ? {
                        left: editorBox.x,
                        top: editorBox.y,
                        right: editorBox.x + editorBox.width,
                        bottom: editorBox.y + editorBox.height
                    }
                    : null;
                const score = (node) => {
                    const accept = String(node.getAttribute('accept') || '').toLowerCase();
                    const text = (() => {
                        let current = node;
                        const parts = [];
                        for (let depth = 0; current && depth < 5; depth += 1, current = current.parentElement) {
                            parts.push(current.getAttribute?.('aria-label') || '');
                            parts.push(current.getAttribute?.('title') || '');
                            parts.push(current.innerText || current.textContent || '');
                            parts.push(current.getAttribute?.('class') || '');
                        }
                        return parts.join(' ');
                    })();
                    let value = 0;
                    if (accept.includes('image')) value += 12;
                    if (/(图片|照片|相册|上传)/i.test(text)) value += 10;
                    if (/(发布作品|视频上传|选择视频)/i.test(text)) value -= 20;
                    if (editorRect) {
                        const owner = node.parentElement?.getBoundingClientRect?.();
                        if (owner) {
                            const dx = Math.max(editorRect.left - owner.right, owner.left - editorRect.right, 0);
                            const dy = Math.max(editorRect.top - owner.bottom, owner.top - editorRect.bottom, 0);
                            value += Math.max(0, 10 - (dx + dy) / 120);
                        }
                    }
                    return value;
                };
                const inputs = [...document.querySelectorAll('input[type=\"file\"]')];
                inputs.sort((a, b) => score(b) - score(a));
                const input = inputs[0];
                if (!input || score(input) < 1) return false;
                input.setAttribute('data-synapse-comment-image-input', token);
                return true;
            }""",
                [input_token, editor_box],
            ))
            if input_found:
                candidate = page.locator(
                    f'[data-synapse-comment-image-input="{input_token}"]'
                ).first
                if await candidate.count() <= 0:
                    input_found = False
                else:
                    input_locator = candidate
        except Exception:
            input_found = False
        if not input_found:
            try:
                await page.wait_for_timeout(250)
            except Exception:
                await asyncio.sleep(0.25)
    if not input_found:
        _log_douyin_comment_stage(record_id, "comment_image_input_not_found")
        return False

    try:
        upload_input = input_locator or page.locator(
            f'[data-synapse-comment-image-input="{input_token}"]'
        ).first
        await upload_input.set_input_files([str(path) for path in image_files])
        await page.wait_for_timeout(1200)
        selected_count = await upload_input.evaluate(
            "element => element.files ? element.files.length : 0"
        )
        preview_attached = False
        if int(selected_count or 0) < len(image_files):
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if await _douyin_comment_image_attached(page, editor_box, len(image_files)):
                    preview_attached = True
                    break
                await page.wait_for_timeout(300)
        success = int(selected_count or 0) >= len(image_files) or preview_attached
        _log_douyin_comment_stage(
            record_id,
            "comment_images_uploaded",
            method="input",
            requested=len(image_files),
            selected=selected_count,
            preview_attached=preview_attached,
            success=success,
        )
        return success
    except Exception as exc:
        _log_douyin_comment_stage(record_id, "comment_image_upload_failed", error=str(exc)[:500])
        return False


class _DouyinCommentVerificationTimeout(RuntimeError):
    """The user did not finish the platform verification within the wait window."""


async def _find_douyin_comment_send_button(page: Any, editor: Any = None) -> Optional[Any]:
    token = f"synapse-{uuid.uuid4().hex}"
    editor_box = None
    if editor is not None:
        try:
            editor_box = await editor.bounding_box()
        except Exception:
            editor_box = None
    try:
        found = bool(await page.evaluate(
            """([token, editorBox]) => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const accepted = new Set(['发送', '发布', '发表评论']);
                const geometric = [];
                const editorRect = editorBox && Number.isFinite(editorBox.x)
                    ? {
                        left: editorBox.x,
                        top: editorBox.y,
                        right: editorBox.x + editorBox.width,
                        bottom: editorBox.y + editorBox.height
                    }
                    : null;
                const nearEditor = (rect) => {
                    const centerX = rect.left + rect.width / 2;
                    const centerY = rect.top + rect.height / 2;
                    if (centerY < 0 || centerY > height || centerX < 0 || centerX > width) {
                        return false;
                    }
                    if (!editorRect) {
                        return centerX >= width * 0.88 && centerY >= height * 0.78;
                    }
                    // The image preview can make the composer taller and move
                    // the submit control below the textbox. Keep the search
                    // anchored to the editor, but allow the full right side
                    // of that composer rather than only one textbox row.
                    const dx = Math.max(editorRect.left - rect.right, rect.left - editorRect.right, 0);
                    const dy = Math.max(editorRect.top - rect.bottom, rect.top - editorRect.bottom, 0);
                    return dx <= 280 && dy <= 120 &&
                        centerX >= Math.max(0, editorRect.left - 24) &&
                        centerX <= Math.min(width - 4, editorRect.right + 280) &&
                        centerY >= Math.max(0, editorRect.top - 36) &&
                        centerY <= Math.min(height, editorRect.bottom + 120);
                };
                const looksSendColored = (owner) => {
                    const fragments = [];
                    let node = owner;
                    for (let depth = 0; node && depth < 8; depth += 1, node = node.parentElement) {
                        const style = window.getComputedStyle(node);
                        fragments.push([
                            style.backgroundColor || '',
                            style.color || '',
                            style.fill || '',
                            node.getAttribute('fill') || '',
                            node.getAttribute('class') || ''
                        ].join(' '));
                    }
                    for (const path of owner.querySelectorAll?.('path, svg') || []) {
                        const style = window.getComputedStyle(path);
                        fragments.push([
                            style.backgroundColor || '',
                            style.color || '',
                            style.fill || '',
                            path.getAttribute('fill') || '',
                            path.getAttribute('class') || ''
                        ].join(' '));
                    }
                    const colorText = fragments.join(' ');
                    const colors = colorText.match(/rgba?\(\s*([\d.]+)[, ]+\s*([\d.]+)[, ]+\s*([\d.]+)/gi) || [];
                    if (colors.some((value) => {
                        const parts = value.match(/[\d.]+/g)?.map(Number) || [];
                        return parts[0] >= 180 && parts[0] - parts[1] >= 70 && parts[0] - parts[2] >= 50 && parts[1] <= 130;
                    })) {
                        return true;
                    }
                    return /#fe2c55|#ff2c55|#ff2d55|#ff4d6d|comment-send|send-comment|submit-comment/i
                        .test(colorText);
                };
                const nodes = Array.from(document.querySelectorAll(
                    'button, [role="button"], [tabindex="0"], input[type="button"], input[type="submit"], svg, div, span, [class*="send"], [class*="Send"], [class*="submit"], [class*="Submit"]'
                ));
                for (const node of nodes) {
                    const semanticOwner = node.matches('button, [role="button"], [tabindex="0"], input[type="button"], input[type="submit"]')
                        ? node
                        : node.closest('button, [role="button"], input[type="button"], input[type="submit"]');
                    const owner = semanticOwner || node;
                    const rect = owner.getBoundingClientRect();
                    const style = window.getComputedStyle(owner);
                    if (style.display === 'none' || style.visibility === 'hidden' ||
                        rect.width < 8 || rect.height < 8 ||
                        rect.bottom <= 0 || rect.right <= 0 ||
                        rect.top >= height || rect.left >= width) {
                        continue;
                    }
                    if (owner.getAttribute('aria-disabled') === 'true' || owner.hasAttribute('disabled')) {
                        continue;
                    }
                    const label = (owner.getAttribute('aria-label') || '').trim();
                    const title = (owner.getAttribute('title') || '').trim();
                    const text = (owner.innerText || owner.textContent || '').trim();
                    if ((accepted.has(text) || accepted.has(label) || accepted.has(title)) &&
                        nearEditor(rect)) {
                        owner.setAttribute('data-synapse-comment-send-target', token);
                        return true;
                    }
                    const centerX = rect.left + rect.width / 2;
                    const centerY = rect.top + rect.height / 2;
                    const textLooksWrong = text === '...' || text.includes('回复') || text.includes('分享');
                    const classLooksWrong = /comment-item|reply|share/i.test(String(owner.className || ''));
                    const className = String(owner.className || '');
                    const hasSendClass = /send|submit|publish/i.test(className);
                    const colored = looksSendColored(owner);
                    // Douyin's comment submit control is currently a red SVG
                    // icon without button semantics. Its click handler lives
                    // on the bubbling chain, so the SVG itself is a valid
                    // target when the geometry and color checks are strict.
                    const clickable = style.cursor === 'pointer' || hasSendClass ||
                        owner.hasAttribute('onclick') || owner.getAttribute('role') === 'button' || colored;
                    if (nearEditor(rect) && clickable && !textLooksWrong && !classLooksWrong &&
                        rect.width <= 96 && rect.height <= 96 && (colored || hasSendClass || rect.width <= 48)) {
                        geometric.push({
                            owner,
                            centerX,
                            centerY,
                            colored,
                            hasSendClass,
                            distance: editorRect
                                ? Math.abs(centerX - editorRect.right) + Math.abs(centerY - editorRect.bottom)
                                : 0,
                            area: rect.width * rect.height
                        });
                    }
                }
                geometric.sort((a, b) =>
                    Number(b.colored) - Number(a.colored) ||
                    Number(b.hasSendClass) - Number(a.hasSendClass) ||
                    a.distance - b.distance ||
                    b.centerX - a.centerX ||
                    b.area - a.area
                );
                const picked = geometric[0]?.owner;
                if (!picked) {
                    // Last-resort bounded fallback for layouts where the
                    // composer and textbox are separate DOM subtrees. It only
                    // accepts a small red clickable control in the lower-right
                    // comment area and still excludes reply/share controls.
                    const fallback = [];
                    for (const node of nodes) {
                        const semanticOwner = node.matches('button, [role="button"], [tabindex="0"], input[type="button"], input[type="submit"]')
                            ? node
                            : node.closest('button, [role="button"], input[type="button"], input[type="submit"]');
                        const owner = semanticOwner || node;
                        const rect = owner.getBoundingClientRect();
                        const style = window.getComputedStyle(owner);
                        const text = (owner.innerText || owner.textContent || '').trim();
                        const className = String(owner.className || '');
                        if (style.display === 'none' || style.visibility === 'hidden' ||
                            rect.width < 8 || rect.height < 8 || rect.width > 120 || rect.height > 120 ||
                            rect.right <= 0 || rect.bottom <= 0 || rect.top >= height || rect.left >= width ||
                            rect.left < width * 0.72 || rect.top < height * 0.55 ||
                            /comment-item|reply|share/i.test(`${className} ${text}`) ||
                            !looksSendColored(owner)) {
                            continue;
                        }
                        fallback.push({owner, distance: editorRect
                            ? Math.abs((rect.left + rect.width / 2) - editorRect.right) +
                                Math.abs((rect.top + rect.height / 2) - editorRect.bottom)
                            : 0});
                    }
                    fallback.sort((a, b) => a.distance - b.distance);
                    const fallbackOwner = fallback[0]?.owner;
                    if (fallbackOwner) {
                        fallbackOwner.setAttribute('data-synapse-comment-send-target', token);
                        return true;
                    }
                }
                if (!picked) {
                    return false;
                }
                picked.setAttribute('data-synapse-comment-send-target', token);
                return true;
            }""",
            [token, editor_box],
        ))
    except Exception:
        return None
    if not found:
        try:
            diagnostics = await page.evaluate(
                """(editorBox) => {
                    const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                    const height = window.innerHeight || document.documentElement.clientHeight || 720;
                    const items = [];
                    for (const node of document.querySelectorAll('button, [role=\"button\"], svg, div, span')) {
                        const rect = node.getBoundingClientRect();
                        const style = window.getComputedStyle(node);
                        if (rect.width < 8 || rect.height < 8 || rect.right <= 0 || rect.bottom <= 0 ||
                            rect.left >= width || rect.top >= height || style.display === 'none' || style.visibility === 'hidden') continue;
                        const text = (node.innerText || node.textContent || '').trim();
                        const className = String(node.className || '');
                        const color = [style.backgroundColor, style.color, style.fill].join(' ');
                        if (rect.left >= width * 0.65 && rect.top >= height * 0.5) {
                            items.push({tag: node.tagName, rect: {
                                x: Math.round(rect.x), y: Math.round(rect.y),
                                width: Math.round(rect.width), height: Math.round(rect.height)},
                                text: text.slice(0, 60), className: className.slice(0, 160),
                                aria: node.getAttribute('aria-label') || '', title: node.getAttribute('title') || '',
                                cursor: style.cursor, color: color.slice(0, 180)});
                        }
                    }
                    return items.slice(-40);
                }""",
                editor_box,
            )
            _log_douyin_comment_stage(
                "",
                "send_button_diagnostics",
                editor_box=editor_box,
                candidates=diagnostics,
            )
        except Exception:
            pass
        return None
    target = page.locator(f'[data-synapse-comment-send-target="{token}"]')
    try:
        if await target.count() > 0 and await target.first.is_visible():
            return target.first
    except Exception:
        pass
    return None


async def _verify_target_video_before_send(
    page: Any,
    expected_aweme_id: str,
    record_id: str = "",
) -> Optional[str]:
    """Re-check the target video right before the send click.

    Typing the comment, uploading images and locating the send button can take
    long enough for the feed to be replaced. This last gate makes sure the click
    cannot land on a different video, without pausing playback. It is a no-op
    for callers that do not pass an explicit target id (for example the warmup
    comment flow).
    """
    if not expected_aweme_id:
        return None

    actual_aweme_id = await _current_douyin_aweme_id(page)
    if actual_aweme_id == expected_aweme_id:
        return None

    error = (
        "点击发送前目标视频已切换，已停止发送："
        f"期望 {expected_aweme_id}，实际 {actual_aweme_id or '未识别'}"
    )
    _log_douyin_comment_stage(
        record_id,
        "pre_send_target_mismatch",
        expected_aweme_id=expected_aweme_id,
        actual_aweme_id=actual_aweme_id or "missing",
    )
    logger.warning(f"[AccountWarmup] {error} record={record_id}")
    return error


async def _send_comment_in_panel(
    page: Any,
    text: str,
    *,
    account_id: str = "",
    record_id: str = "",
    wait_for_verification: bool = False,
    verification_state_callback: Optional[Callable[[str], None]] = None,
    expected_aweme_id: str = "",
    image_paths: Iterable[str | Path] = (),
) -> Optional[Dict[str, Any]]:
    verification_waited = False
    try:
        original_page_url = str(getattr(page, "url", "") or "")
        requested_aweme_id = str(expected_aweme_id or "").strip()
        current_aweme_id = await _current_douyin_aweme_id(page)
        if requested_aweme_id and current_aweme_id != requested_aweme_id:
            error = (
                "当前评论页面与任务选中视频不一致，已停止发送："
                f"期望 {requested_aweme_id}，实际 {current_aweme_id or '未识别'}"
            )
            _log_douyin_comment_stage(
                record_id,
                "target_video_mismatch",
                expected_aweme_id=requested_aweme_id,
                actual_aweme_id=current_aweme_id or "missing",
            )
            logger.warning(f"[AccountWarmup] {error} record={record_id}")
            return {"target_mismatch": True, "error": error}
        expected_aweme_id = requested_aweme_id or current_aweme_id
        editor = await _find_douyin_comment_editor(page)
        if editor is None:
            activated = await _activate_douyin_comment_editor(page)
            _log_douyin_comment_stage(record_id, "editor_activated", activated=activated)
            if activated:
                editor = await _find_douyin_comment_editor(page)
        _log_douyin_comment_stage(record_id, "editor_found", found=bool(editor))
        if editor is None:
            logger.warning(
                f"[AccountWarmup] Douyin comment editor not found record={record_id}"
            )
            return None
        filled = await _fill_douyin_comment_editor(page, editor, text)
        _log_douyin_comment_stage(record_id, "text_filled", success=filled)
        if not filled:
            logger.warning(
                f"[AccountWarmup] Douyin comment editor fill verification failed record={record_id}"
            )
            return None
        if not await _upload_douyin_comment_images(
            page,
            editor,
            image_paths,
            record_id=record_id,
        ):
            logger.warning(
                f"[AccountWarmup] Douyin comment image upload failed record={record_id}"
            )
            return {
                "image_upload_failed": True,
                "error": "抖音评论图片上传失败，未点击发送",
            }
        await _human_delay(page, 450, 1400)

        send_button = await _find_douyin_comment_send_button(page, editor)
        _log_douyin_comment_stage(record_id, "send_button_found", found=bool(send_button))
        if send_button is None:
            logger.warning(
                f"[AccountWarmup] Douyin comment send button not found record={record_id}"
            )
            return None

        # Keep collecting responses for this exact video and text. The first
        # request can be a verification/challenge response; after manual
        # verification Douyin may issue a second request that contains the CID.
        publish_responses: List[Any] = []
        publish_response_event = asyncio.Event()

        def _on_publish_response(response: Any) -> None:
            if _matches_douyin_comment_publish_response(
                response,
                expected_aweme_id=expected_aweme_id,
                expected_text=text,
            ):
                publish_responses.append(response)
                publish_response_event.set()

        page.on("response", _on_publish_response)
        # Do not accept a stale matching response that was emitted before the
        # send click. The listener is attached before clicking only so no
        # response window is lost during the click itself.
        response_start_index = len(publish_responses)
        try:
            # Final gate before the irreversible click: the target may have
            # changed while the text was typed or the images were uploaded.
            pre_send_error = await _verify_target_video_before_send(
                page,
                requested_aweme_id,
                record_id,
            )
            if pre_send_error:
                return {"target_mismatch": True, "error": pre_send_error}
            await send_button.click()
            _log_douyin_comment_stage(record_id, "publish_click_sent")
            # Wait a few seconds after the click before probing: the comment
            # result and any captcha usually render within 2-5 seconds, and a
            # too-early probe would either miss the challenge or misreport the
            # publish result.
            await _human_delay(page, 2000, 5000)
            if await _douyin_comment_verification_required(page):
                logger.warning(
                    f"[AccountWarmup] Douyin comment verification required record={record_id}"
                )
                if not wait_for_verification:
                    return None
                verification_waited = True
                # Requests already seen before the verification prompt are
                # challenge traffic. Keep the boundary before waiting so a
                # final publish response emitted while the prompt disappears
                # is still included.
                response_start_index = len(publish_responses)
                if verification_state_callback:
                    verification_state_callback("waiting_verification")
                completed = await _wait_for_douyin_comment_verification(page, timeout_seconds=120)
                if not completed:
                    raise _DouyinCommentVerificationTimeout(
                        "等待人工验证时浏览器页面被关闭，未能完成验证"
                    )
                if verification_state_callback:
                    verification_state_callback("running")
                _log_douyin_comment_stage(record_id, "verification_completed")

            response_candidates = await _wait_for_douyin_comment_publish_response(
                publish_responses,
                publish_response_event,
                response_start_index,
                DOUYIN_COMMENT_PUBLISH_TIMEOUT_MS,
            )
        finally:
            try:
                page.remove_listener("response", _on_publish_response)
            except Exception:
                try:
                    page.off("response", _on_publish_response)
                except Exception:
                    pass

        _log_douyin_comment_stage(
            record_id,
            "publish_request_seen",
            response_count=len(response_candidates),
            after_verification=verification_waited,
        )

        # Prefer a response with a valid CID. This handles a challenge response
        # followed by the actual publish response without retrying the comment.
        selected_response: Optional[Any] = None
        selected_response_data: Optional[Dict[str, Any]] = None
        selected_response_error: Optional[Exception] = None
        last_response: Optional[Any] = None
        last_response_data: Optional[Dict[str, Any]] = None
        last_response_error: Optional[Exception] = None
        for candidate in response_candidates:
            candidate_data: Optional[Dict[str, Any]] = None
            candidate_error: Optional[Exception] = None
            try:
                raw_data = await candidate.json()
                if isinstance(raw_data, dict):
                    candidate_data = raw_data
                else:
                    candidate_error = ValueError("抖音评论发布响应不是JSON对象")
            except Exception as exc:
                candidate_error = exc

            last_response = candidate
            last_response_data = candidate_data
            last_response_error = candidate_error
            candidate_comment = (
                candidate_data.get("comment")
                if isinstance(candidate_data, dict)
                else None
            )
            candidate_status_code = (
                candidate_data.get("status_code")
                if isinstance(candidate_data, dict)
                else None
            )
            candidate_cid = (
                str((candidate_comment or {}).get("cid") or "")
                if isinstance(candidate_comment, dict)
                else ""
            )
            if candidate_status_code == 0 and candidate_cid:
                selected_response = candidate
                selected_response_data = candidate_data
                selected_response_error = candidate_error
                break

        publish_response = selected_response or last_response
        if publish_response is None:
            raise asyncio.TimeoutError("未收到抖音评论最终发布响应")
        response_data = selected_response_data if selected_response is not None else last_response_data
        response_error = selected_response_error if selected_response is not None else last_response_error

        request_data = _parse_douyin_comment_publish_request(publish_response.request)
        request_aweme_id = str(request_data.get("aweme_id") or "")
        request_text = str(request_data.get("text") or "")
        if expected_aweme_id and request_aweme_id and request_aweme_id != expected_aweme_id:
            logger.warning(
                f"[AccountWarmup] Douyin publish response aweme mismatch record={record_id} "
                f"expected={expected_aweme_id} actual={request_aweme_id}"
            )
            return None
        if request_text and request_text != text:
            logger.warning(
                f"[AccountWarmup] Douyin publish response text mismatch record={record_id}"
            )
            return None
        http_status = int(getattr(publish_response, "status", 0) or 0)
        if response_error is not None or not isinstance(response_data, dict):
            response_error = response_error or ValueError("抖音评论发布响应不是JSON对象")
            ui_confirmed = await _douyin_comment_publish_ui_confirmed(page)
            _log_douyin_comment_stage(
                record_id,
                "publish_response",
                http_status=http_status,
                json_error=type(response_error).__name__,
                cid_present=False,
                ui_confirmed=ui_confirmed,
            )
            logger.warning(
                "[AccountWarmup] Douyin comment publish response unreadable "
                f"record={record_id} aweme_id={request_aweme_id or expected_aweme_id} "
                f"http_status={http_status} error={response_error}"
            )
            if verification_waited and ui_confirmed:
                return {
                    "publish_unconfirmed": True,
                    "verification_completed": True,
                    "error": "人工验证已完成，页面显示评论已发布，但抖音未返回可解析的 CID；已停止后续发送，等待人工确认",
                }
            return None
        comment = response_data.get("comment") if isinstance(response_data, dict) else None
        status_code = response_data.get("status_code") if isinstance(response_data, dict) else None
        cid = str((comment or {}).get("cid") or "") if isinstance(comment, dict) else ""
        _log_douyin_comment_stage(
            record_id,
            "publish_response",
            http_status=http_status,
            status_code=status_code,
            cid_present=bool(cid),
        )
        if status_code != 0 or not cid:
            ui_confirmed = await _douyin_comment_publish_ui_confirmed(page)
            logger.warning(
                "[AccountWarmup] Douyin comment publish rejected "
                f"record={record_id} aweme_id={request_data.get('aweme_id', '')} "
                f"http_status={http_status} status_code={status_code} cid_present={bool(cid)}"
            )
            if verification_waited and ui_confirmed:
                return {
                    "publish_unconfirmed": True,
                    "verification_completed": True,
                    "error": "人工验证已完成，页面显示评论已发布，但抖音未返回有效 CID；已停止后续发送，等待人工确认",
                }
            return None

        aweme_id = str(request_data.get("aweme_id") or expected_aweme_id or "")
        response_user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
        reply_id = str(comment.get("reply_id") or request_data.get("reply_id") or "")
        reply_to_reply_id = str(
            comment.get("reply_to_reply_id") or request_data.get("reply_to_reply_id") or ""
        )
        lifecycle_record = {
            "account_id": str(account_id or ""),
            "account_uid": response_user.get("uid") or response_user.get("uid_str"),
            "account_sec_uid": response_user.get("sec_uid"),
            "account_unique_id": response_user.get("unique_id"),
            "cid": cid,
            "aweme_id": aweme_id,
            "video_url": f"https://www.douyin.com/video/{aweme_id}",
            "original_page_url": original_page_url,
            "text": str(comment.get("text") or request_data.get("text") or text),
            "douyin_create_time": comment.get("create_time"),
            "comment_type": "reply" if reply_id not in {"", "0"} else "comment",
            "reply_id": reply_id or None,
            "reply_to_reply_id": reply_to_reply_id or None,
            "status": "active",
            "warmup_record_id": str(record_id or "") or None,
        }
        persisted = douyin_comment_lifecycle_service.persist_published_comment(lifecycle_record)
        logger.info(
            "[AccountWarmup] Douyin comment captured "
            f"record={record_id} account_id={account_id} aweme_id={aweme_id} "
            f"cid={cid} storage={persisted.get('storage')}"
        )
        return persisted
    except _DouyinCommentVerificationTimeout as exc:
        return {
            "verification_required": True,
            "verification_completed": False,
            "error": str(exc),
        }
    except Exception as exc:
        if verification_waited:
            return {
                "verification_required": True,
                "verification_completed": True,
                "publish_unconfirmed": True,
                "error": "人工验证已完成，但未能确认评论是否发布，未自动重复发送",
            }
        logger.warning(
            f"[AccountWarmup] Douyin comment publish capture failed record={record_id}: {exc}"
        )
        return None


async def _is_douyin_video_page(page: Any) -> bool:
    try:
        if "/video/" in page.url or "modal_id=" in page.url:
            return True
        return bool(await page.evaluate(
            """() => {
                const text = document.body.innerText || "";
                return text.includes("发一条友好的弹幕吧") ||
                    text.includes("留下你的精彩评论吧") ||
                    !!document.querySelector('video');
            }"""
        ))
    except Exception:
        return False


async def _open_first_video(page: Any) -> bool:
    selectors = [
        'a[href^="https://www.douyin.com/video/"]',
        'a[href*="douyin.com/video/"]',
        'a[href^="/video/"]',
        'a[href*="modal_id="]',
    ]
    for selector in selectors:
        try:
            locator = page.locator(selector)
            count = await locator.count()
            if count <= 0:
                continue
            target = locator.nth(0)
            try:
                await target.scroll_into_view_if_needed(timeout=1500)
            except Exception:
                pass
            await _human_delay(page, 250, 1000)
            await target.click(timeout=2500)
            await _human_delay(page, 2200, 4500)
            await _dismiss_douyin_overlays(page)
            if await _is_douyin_video_page(page):
                return True
        except Exception:
            continue
    try:
        opened = await page.evaluate(
            """() => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const candidates = Array.from(document.querySelectorAll('a, div, section, li'))
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const text = (element.innerText || element.textContent || "").trim();
                        const href = element.getAttribute && (element.getAttribute("href") || "");
                        const media = element.querySelector && element.querySelector("img[src], video, canvas");
                        return { element, rect, text, href, hasMedia: Boolean(media) };
                    })
                    .filter((item) => {
                        const { rect, text, href, hasMedia } = item;
                        return rect.width > 120 && rect.height > 120 &&
                            rect.left > width * 0.10 && rect.left < width * 0.78 &&
                            rect.top > height * 0.18 && rect.top < height * 0.92 &&
                            (href.includes("/video/") || href.includes("modal_id=") || hasMedia) &&
                            (/\\d{1,2}:\\d{2}/.test(text) || text.includes("#") || text.length > 8 || hasMedia);
                    })
                    .sort((a, b) => (a.rect.top - b.rect.top) || (a.rect.left - b.rect.left));
                const target = candidates[0]?.element;
                if (!target) {
                    return false;
                }
                target.scrollIntoView({ block: "center", inline: "center" });
                const rect = target.getBoundingClientRect();
                const x = Math.max(1, Math.min(width - 2, rect.left + rect.width / 2));
                const y = Math.max(1, Math.min(height - 2, rect.top + Math.min(rect.height * 0.35, 90)));
                const clickable = document.elementFromPoint(x, y) || target;
                clickable.dispatchEvent(new MouseEvent("mousemove", { bubbles: true, clientX: x, clientY: y }));
                clickable.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, clientX: x, clientY: y }));
                clickable.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, clientX: x, clientY: y }));
                clickable.dispatchEvent(new MouseEvent("click", { bubbles: true, clientX: x, clientY: y }));
                return true;
            }"""
        )
        if opened:
            await _human_delay(page, 2500, 5200)
            await _dismiss_douyin_overlays(page)
            return await _is_douyin_video_page(page)
    except Exception:
        pass
    return False


async def _open_video_at_search_result(page: Any, offset: int = 0) -> bool:
    selectors = [
        'a[href^="https://www.douyin.com/video/"]',
        'a[href*="douyin.com/video/"]',
        'a[href^="/video/"]',
        'a[href*="modal_id="]',
    ]
    for selector in selectors:
        try:
            locator = page.locator(selector)
            count = await locator.count()
            if count <= 0:
                continue
            target = locator.nth(min(max(offset, 0), count - 1))
            try:
                await target.scroll_into_view_if_needed(timeout=1500)
            except Exception:
                pass
            await _human_delay(page, 250, 1000)
            await target.click(timeout=2500)
            await _human_delay(page, 2200, 4500)
            await _dismiss_douyin_overlays(page)
            return "/video/" in page.url or "modal_id=" in page.url
        except Exception:
            continue
    try:
        click_targets = await page.evaluate(
            """() => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.visibility !== "hidden" && style.display !== "none" &&
                        Number(style.opacity || 1) > 0 && rect.width > 80 && rect.height > 80;
                };
                const items = Array.from(document.querySelectorAll('a, div, section, li'))
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const text = (element.innerText || element.textContent || "").trim();
                        const href = element.getAttribute && (element.getAttribute("href") || "");
                        const img = element.querySelector && element.querySelector("img, video, canvas");
                        return { element, rect, text, href, hasMedia: Boolean(img) };
                    })
                    .filter((item) => {
                        const { element, rect, text, href, hasMedia } = item;
                        if (!visible(element)) return false;
                        if (rect.left < width * 0.08 || rect.left > width * 0.80) return false;
                        if (rect.top < height * 0.16 || rect.top > height * 0.90) return false;
                        const looksLikeVideo = href.includes("/video/") || href.includes("modal_id=") ||
                            hasMedia || /\\d{1,2}:\\d{2}/.test(text) || text.includes("#");
                        return looksLikeVideo;
                    })
                    .sort((a, b) => (a.rect.top - b.rect.top) || (a.rect.left - b.rect.left));
                return items.slice(0, 8).map((item) => {
                    const rect = item.rect;
                    return {
                        x: Math.max(8, Math.min(width - 8, rect.left + Math.min(rect.width * 0.5, 180))),
                        y: Math.max(8, Math.min(height - 8, rect.top + Math.min(rect.height * 0.42, 140))),
                    };
                });
            }"""
        )
        targets = click_targets or []
        start_index = min(max(offset, 0), max(0, len(targets) - 1))
        for point in targets[start_index:]:
            await _human_delay(page, 350, 1100)
            await page.mouse.move(float(point["x"]), float(point["y"]))
            await _human_delay(page, 150, 500)
            await page.mouse.click(float(point["x"]), float(point["y"]))
            await _human_delay(page, 2600, 5200)
            await _dismiss_douyin_overlays(page)
            if await _is_douyin_video_page(page):
                return True
            try:
                await page.mouse.dblclick(float(point["x"]), float(point["y"]))
                await _human_delay(page, 2600, 5200)
                await _dismiss_douyin_overlays(page)
                if await _is_douyin_video_page(page):
                    return True
            except Exception:
                pass
    except Exception:
        pass
    return False


async def _open_douyin_video_with_retries(page: Any, *, start_offset: int = 0, attempts: int = 4) -> bool:
    for attempt in range(max(1, attempts)):
        offset = start_offset + attempt
        opened = await _open_first_video(page) or await _open_video_at_search_result(page, offset)
        if opened:
            return True
        try:
            await page.mouse.wheel(0, random.randint(450, 950))
        except Exception:
            pass
        await _human_delay(page, 900, 2200)
    return False


async def _wait_for_douyin_search_videos_loaded(page: Any, timeout_ms: int = 20000) -> bool:
    try:
        return bool(await page.wait_for_function(
            """() => {
                const visible = (el) => {
                    const rect = el.getBoundingClientRect();
                    const style = window.getComputedStyle(el);
                    return rect.width > 80 && rect.height > 80 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none" &&
                        Number(style.opacity || 1) > 0;
                };
                const videoLinks = Array.from(document.querySelectorAll(
                    'a[href*="/video/"], a[href*="modal_id="]'
                )).filter(visible);
                if (videoLinks.length > 0) return true;
                const cards = Array.from(document.querySelectorAll('a, div, section, li'))
                    .filter((el) => {
                        if (!visible(el)) return false;
                        const rect = el.getBoundingClientRect();
                        const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                        const height = window.innerHeight || document.documentElement.clientHeight || 720;
                        if (rect.left < width * 0.10 || rect.left > width * 0.86) return false;
                        if (rect.top < height * 0.20 || rect.top > height * 0.95) return false;
                        const text = (el.innerText || el.textContent || "").trim();
                        const media = el.querySelector("img[src], video, canvas");
                        if (!media) return false;
                        return /\\d{1,2}:\\d{2}/.test(text) || text.includes("#") || text.length > 8 || Boolean(media);
                    });
                return cards.length > 0;
            }""",
            timeout=timeout_ms,
        ))
    except Exception:
        return False


async def _goto_with_retry(
    page: Any,
    url: str,
    *,
    record_id: str = "",
    wait_until: str = "domcontentloaded",
    timeout: int = 45000,
    attempts: int = 2,
) -> None:
    last_error: Optional[Exception] = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            await page.goto(url, wait_until=wait_until, timeout=timeout)
            return
        except Exception as exc:
            last_error = exc
            if attempt >= max(1, attempts):
                break
            logger.warning(
                f"[AccountWarmup] page goto failed, retrying record={record_id} "
                f"attempt={attempt} url={url}: {exc}"
            )
            await page.wait_for_timeout(random.randint(3000, 7000))
    if last_error:
        raise last_error


async def _enter_douyin_from_creator(context: Any, page: Any, keyword: str, record_id: str = "") -> Any:
    search_url = f"https://www.douyin.com/search/{quote(keyword)}?type=video"
    creator_url = "https://creator.douyin.com/creator-micro/home"
    try:
        await _goto_with_retry(page, creator_url, record_id=record_id, wait_until="domcontentloaded", timeout=45000, attempts=2)
        await _human_delay(page, 3000, 6200)
    except Exception as exc:
        logger.warning(
            f"[AccountWarmup] douyin creator entry failed, falling back to direct search "
            f"record={record_id}: {exc}"
        )
        _update_record_fields(
            record_id,
            content_note="创作者中心入口不可用，正在回退到抖音主站搜索入口",
        )
    # Do not click broad "抖音" text links here: Creator Center also contains
    # legal/qualification document links that can open 营业执照 images.
    await _goto_with_retry(page, search_url, record_id=record_id, wait_until="domcontentloaded", timeout=45000, attempts=2)
    await _human_delay(page, 3000, 6200)
    return page


async def _search_douyin_keyword(page: Any, keyword: str, record_id: str = "") -> bool:
    # A video opened from search keeps the /search/ path and adds modal_id.
    # Treat that as a video modal, not as an already-ready search results page.
    if "/search/" in page.url and quote(keyword) in page.url and "modal_id=" not in page.url:
        return True

    search_url = f"https://www.douyin.com/search/{quote(keyword)}?type=video"
    for selector in [
        'input[placeholder*="搜索"]',
        'input[type="search"]',
        'input.search-input',
        'input[type="text"]',
        'input[class*="search"]',
    ]:
        try:
            locator = page.locator(selector)
            count = await locator.count()
            if count <= 0:
                continue
            target = locator.nth(0)
            await target.wait_for(state="visible", timeout=2500)
            await _human_delay(page, 250, 1000)
            await target.click(timeout=2500)
            await _human_delay(page, 400, 1300)
            await target.fill(keyword, timeout=2500)
            await _human_delay(page, 500, 1600)
            await page.keyboard.press("Enter")
            await _human_delay(page, 3800, 7200)
            return True
        except Exception:
            continue

    await _goto_with_retry(page, search_url, record_id=record_id, wait_until="domcontentloaded", timeout=45000, attempts=2)
    await _human_delay(page, 3800, 7200)
    return "/search/" in page.url


async def _close_douyin_search_video_modal(page: Any) -> bool:
    """Close a video opened from Douyin search results without re-running the search."""
    current_url = str(getattr(page, "url", "") or "")
    if "/search/" not in current_url or "modal_id=" not in current_url:
        return False

    try:
        viewport = page.viewport_size or {"width": 1280, "height": 720}
        width = float(viewport.get("width") or 1280)
        height = float(viewport.get("height") or 720)
        close_point = await page.evaluate(
            """() => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const candidates = [];
                const seen = new Set();
                const nodes = document.querySelectorAll(
                    'button, [role="button"], [aria-label], [title], svg, div, span'
                );
                for (const node of nodes) {
                    const owner = node.closest('button, [role="button"]') || node;
                    if (seen.has(owner)) continue;
                    seen.add(owner);
                    const rect = owner.getBoundingClientRect();
                    const style = window.getComputedStyle(owner);
                    if (style.display === 'none' || style.visibility === 'hidden' ||
                        Number(style.opacity || 1) <= 0 || rect.width < 16 || rect.height < 16 ||
                        rect.width > 160 || rect.height > 160 || rect.left < 0 || rect.top < 0 ||
                        rect.left > 180 || rect.top > 180) {
                        continue;
                    }
                    const text = [
                        owner.innerText || '',
                        owner.getAttribute('aria-label') || '',
                        owner.getAttribute('title') || '',
                        owner.getAttribute('class') || ''
                    ].join(' ').trim();
                    const centerX = rect.left + rect.width / 2;
                    const centerY = rect.top + rect.height / 2;
                    const distance = Math.abs(centerX - width * 0.043) +
                        Math.abs(centerY - height * 0.073);
                    let score = 1000 - distance;
                    if (/关闭|返回|退出|close|back|cancel|dismiss|(?:^|[\s_-])[x×✕✖](?:$|[\s_-])/i.test(text)) score += 500;
                    if (centerX <= width * 0.12 && centerY <= height * 0.16) score += 180;
                    candidates.push({ x: centerX, y: centerY, score });
                }
                candidates.sort((a, b) => b.score - a.score);
                return candidates[0] || {
                    x: width * 0.043,
                    y: height * 0.073
                };
            }"""
        )
        points = [close_point, {"x": width * 0.043, "y": height * 0.073}]
        attempted = set()
        for point in points:
            if not isinstance(point, dict) or point.get("x") is None or point.get("y") is None:
                continue
            key = (round(float(point["x"]), 1), round(float(point["y"]), 1))
            if key in attempted:
                continue
            attempted.add(key)
            await _human_delay(page, 250, 700)
            await page.mouse.click(float(point["x"]), float(point["y"]))
            for _ in range(10):
                await page.wait_for_timeout(400)
                updated_url = str(getattr(page, "url", "") or "")
                if "/search/" in updated_url and "modal_id=" not in updated_url:
                    return True
    except Exception as exc:
        logger.warning(f"[AccountWarmup] failed to close Douyin search video modal: {exc}")

    try:
        await page.keyboard.press("Escape")
        for _ in range(8):
            await page.wait_for_timeout(400)
            updated_url = str(getattr(page, "url", "") or "")
            if "/search/" in updated_url and "modal_id=" not in updated_url:
                return True
    except Exception:
        pass
    return False


async def _search_xiaohongshu_keyword(page: Any, keyword: str, record_id: str = "") -> bool:
    search_url = PLATFORM_SEARCH_URLS["xiaohongshu"].format(keyword=quote(keyword))
    try:
        await _goto_with_retry(page, search_url, record_id=record_id, wait_until="domcontentloaded", timeout=60000, attempts=3)
    except Exception as exc:
        if "xiaohongshu.com" not in str(getattr(page, "url", "")):
            raise exc
        logger.warning(f"[AccountWarmup] xiaohongshu search goto aborted but page is alive record={record_id}: {exc}")
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=12000)
        except Exception:
            pass
    await _human_delay(page, 3800, 7200)
    if keyword not in unquote(str(getattr(page, "url", ""))):
        try:
            search_box = page.locator('input[placeholder*="搜索"], input[type="search"], input[type="text"]').first
            await search_box.wait_for(state="visible", timeout=4000)
            await search_box.click(timeout=3000)
            await _human_delay(page, 300, 900)
            await search_box.fill(keyword, timeout=3000)
            await _human_delay(page, 300, 900)
            await page.keyboard.press("Enter")
            await _human_delay(page, 4500, 8000)
        except Exception:
            pass
    return "xiaohongshu.com" in page.url


async def _is_xiaohongshu_login_required(page: Any) -> bool:
    try:
        if "website-login/error" in page.url:
            return True
        body = await page.locator("body").inner_text(timeout=2500)
        markers = ["登录后查看搜索结果", "手机号登录", "输入手机号", "获取验证码"]
        return any(marker in body for marker in markers)
    except Exception:
        return False


async def _confirm_xiaohongshu_login_ready(page: Any, keyword: str, record_id: str = "") -> bool:
    """XHS may briefly show a login modal while search results hydrate."""
    if not await _is_xiaohongshu_login_required(page):
        return True
    logger.warning(f"[AccountWarmup] xiaohongshu login modal detected, retrying page hydration record={record_id}")
    for attempt in range(2):
        try:
            await page.wait_for_timeout(5000 + attempt * 3000)
            if not await _is_xiaohongshu_login_required(page):
                return True
            await _search_xiaohongshu_keyword(page, keyword, record_id=record_id)
            await page.wait_for_timeout(6000)
            if not await _is_xiaohongshu_login_required(page):
                return True
        except Exception as exc:
            logger.warning(f"[AccountWarmup] xiaohongshu login recheck failed record={record_id} attempt={attempt + 1}: {exc}")
    return False


async def _collect_xiaohongshu_note_links(page: Any) -> List[str]:
    try:
        links = await page.evaluate(
            """() => {
                const isNoteUrl = (raw) => /\\/(explore|search_result|discovery\\/item)\\/[A-Za-z0-9_-]+/.test(raw || '');
                const normalize = (raw) => {
                    try { return new URL(raw, location.origin).toString(); } catch (_) { return ''; }
                };
                const add = (raw, urls, seen) => {
                    if (!isNoteUrl(raw)) return;
                    const url = normalize(raw);
                    if (!url || seen.has(url)) return;
                    seen.add(url);
                    urls.push(url);
                };
                const urls = [];
                const seen = new Set();
                const cardSelectors = [
                    'section.note-item',
                    'div.note-item',
                    '[class*="note-item"]',
                    '[class*="feeds-page"] section',
                    '[class*="feeds-page"] div',
                    '[data-v-] section',
                ].join(',');
                for (const card of Array.from(document.querySelectorAll(cardSelectors))) {
                    const rect = card.getBoundingClientRect();
                    if (rect.width < 80 || rect.height < 80) continue;
                    const preferred = card.querySelectorAll('a.cover[href], a.title[href], a[href*="/search_result/"], a[href*="/explore/"], a[href*="/discovery/item/"]');
                    for (const a of Array.from(preferred)) {
                        const rectA = a.getBoundingClientRect();
                        if (rectA.width <= 0 || rectA.height <= 0) continue;
                        add(a.getAttribute('href') || '', urls, seen);
                    }
                }
                if (urls.length > 0) return urls;
                for (const a of Array.from(document.querySelectorAll('a[href*="/search_result/"], a[href*="/explore/"], a[href*="/discovery/item/"]'))) {
                    const rect = a.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0) continue;
                    add(a.getAttribute('href') || '', urls, seen);
                }
                return urls;
            }"""
        )
        return [str(item) for item in links if str(item).startswith("http")]
    except Exception:
        return []


async def _open_xiaohongshu_note_from_search(page: Any, offset: int, record_id: str = "") -> bool:
    async def _is_note_detail() -> bool:
        try:
            has_detail = await page.evaluate(
                """() => Boolean(
                    document.querySelector('.note-detail-mask, .note-container, .note-content, .note-text, .interaction-container, .comments-container')
                )"""
            )
            return bool(has_detail) and not await _is_xiaohongshu_login_required(page)
        except Exception:
            return False

    links = await _collect_xiaohongshu_note_links(page)
    if not links:
        try:
            await _nudge_search_results(page)
        except Exception:
            pass
        links = await _collect_xiaohongshu_note_links(page)

    target = links[min(max(offset, 0), len(links) - 1)] if links else ""
    try:
        click_target = await page.evaluate(
            """(targetUrl) => {
                const sameNote = (href) => {
                    if (!targetUrl) return false;
                    try {
                        const u = new URL(href, location.origin);
                        const t = new URL(targetUrl);
                        return u.pathname === t.pathname;
                    } catch (_) {
                        return false;
                    }
                };
                const anchors = Array.from(document.querySelectorAll(
                    'section.note-item a[href], div.note-item a[href], [class*="note-item"] a[href], a[href*="/search_result/"], a[href*="/explore/"], a[href*="/discovery/item/"]'
                ));
                const target = anchors.find((a) => {
                    const rect = a.getBoundingClientRect();
                    return sameNote(a.getAttribute('href') || '') && rect.width > 10 && rect.height > 10;
                });
                const fallback = Array.from(document.querySelectorAll('section.note-item, div.note-item, [class*="note-item"], a[href*="/search_result/"], a[href*="/explore/"], a[href*="/discovery/item/"]'))
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const style = window.getComputedStyle(element);
                        const text = (element.innerText || element.textContent || "").trim();
                        const media = element.querySelector && element.querySelector("img, video");
                        return { element, rect, style, text, media };
                    })
                    .filter((item) => {
                        const { rect, style, text, media } = item;
                        return rect.width > 90 && rect.height > 90 &&
                            rect.top > 80 && rect.top < (window.innerHeight || 720) - 20 &&
                            rect.left >= 0 && rect.left < (window.innerWidth || 1280) - 40 &&
                            style.visibility !== 'hidden' &&
                            style.display !== 'none' &&
                            Number(style.opacity || 1) > 0 &&
                            (Boolean(media) || text.length > 4);
                    })
                    .sort((a, b) => (a.rect.top - b.rect.top) || (a.rect.left - b.rect.left))[0]?.element;
                const finalTarget = target || fallback;
                if (!finalTarget) return null;
                const targetElement = finalTarget.closest && finalTarget.closest('a[href]') ? finalTarget.closest('a[href]') : finalTarget;
                const finalRectSource = targetElement || finalTarget;
                finalRectSource.scrollIntoView({ block: 'center', inline: 'center' });
                const rect = finalRectSource.getBoundingClientRect();
                if (rect.width <= 10 || rect.height <= 10) return null;
                return {
                    x: rect.left + Math.min(rect.width / 2, Math.max(20, rect.width * 0.5)),
                    y: rect.top + Math.min(rect.height / 2, Math.max(20, rect.height * 0.45))
                };
            }""",
            target,
        )
        if click_target:
            await _human_delay(page, 300, 1200)
            await page.mouse.click(float(click_target["x"]), float(click_target["y"]))
            await _human_delay(page, 2800, 6000)
            if await _is_note_detail():
                return True
        if target:
            await _goto_with_retry(page, target, record_id=record_id, wait_until="domcontentloaded", timeout=45000, attempts=2)
            await _human_delay(page, 2800, 6000)
            return await _is_note_detail()
        return False
    except Exception:
        return False


async def _close_xiaohongshu_note_detail(page: Any) -> bool:
    try:
        close_target = await page.evaluate(
            """() => {
                const candidates = Array.from(document.querySelectorAll('button, div, span, svg')).filter((el) => {
                    const rect = el.getBoundingClientRect();
                    if (rect.width < 18 || rect.height < 18 || rect.width > 90 || rect.height > 90) return false;
                    if (rect.left > 140 || rect.top > 130) return false;
                    const text = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('class') || '').trim();
                    const style = window.getComputedStyle(el);
                    if (style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity || 1) === 0) return false;
                    const looksLikeClose = text.includes('关闭') || text.includes('close') || text.includes('Close') || text === '×' || text === 'X';
                    const nearExpectedSpot = rect.left <= 80 && rect.top <= 80;
                    return looksLikeClose || nearExpectedSpot;
                });
                const target = candidates
                    .map((el) => {
                        const rect = el.getBoundingClientRect();
                        const x = rect.left + rect.width / 2;
                        const y = rect.top + rect.height / 2;
                        const distance = Math.abs(x - 44) + Math.abs(y - 44);
                        return { x, y, distance };
                    })
                    .sort((a, b) => a.distance - b.distance)[0];
                return target || null;
            }"""
        )
        if close_target:
            await _human_delay(page, 250, 1000)
            await page.mouse.click(float(close_target["x"]), float(close_target["y"]))
            await _human_delay(page, 1300, 3200)
        else:
            await _human_delay(page, 250, 1000)
            await page.keyboard.press("Escape")
            await _human_delay(page, 900, 2400)
        still_detail = await page.evaluate(
            """() => Boolean(
                document.querySelector('.note-detail-mask, .note-container, .note-content, .note-text, .interaction-container, .comments-container')
            )"""
        )
        if not still_detail:
            return True
        await _human_delay(page, 250, 1000)
        await page.keyboard.press("Escape")
        await _human_delay(page, 900, 2400)
        still_detail = await page.evaluate(
            """() => Boolean(
                document.querySelector('.note-detail-mask, .note-container, .note-content, .note-text, .interaction-container, .comments-container')
            )"""
        )
        return not bool(still_detail)
    except Exception:
        return False


async def _find_xiaohongshu_follow_point(page: Any) -> Optional[Dict[str, float]]:
    try:
        point = await page.evaluate(
            """() => {
                const selectors = [
                    '.note-detail-follow-btn',
                    '.follow-btn',
                    'button',
                    '[role="button"]',
                    'div'
                ];
                const candidates = selectors
                    .flatMap((selector) => Array.from(document.querySelectorAll(selector)))
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const text = (element.innerText || element.textContent || '').trim();
                        return { element, rect, text };
                    })
                    .filter(({ rect, text }) => {
                        return rect.width > 32 && rect.height > 24 &&
                            rect.left > window.innerWidth * 0.60 &&
                            rect.top < window.innerHeight * 0.25 &&
                            (text === '关注' || text === '+ 关注' || text.includes('关注'));
                    })
                    .sort((a, b) => b.rect.right - a.rect.right);
                const target = candidates[0];
                if (!target) return null;
                return { x: target.rect.left + target.rect.width / 2, y: target.rect.top + target.rect.height / 2 };
            }"""
        )
        if isinstance(point, dict) and point.get("x") is not None and point.get("y") is not None:
            return {"x": float(point["x"]), "y": float(point["y"])}
    except Exception:
        pass
    return None


async def _find_xiaohongshu_interaction_point(page: Any, action: str) -> Optional[Dict[str, float]]:
    if action == "follow":
        return await _find_xiaohongshu_follow_point(page)
    try:
        point = await page.evaluate(
            """(action) => {
                const bars = Array.from(document.querySelectorAll('.interactions.engage-bar, .engage-bar-container, .engage-bar'))
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const text = (element.innerText || element.textContent || '').trim();
                        return { element, rect, text };
                    })
                    .filter(({ rect, text }) => {
                        return rect.width > 260 &&
                            rect.height > 30 &&
                            rect.left > window.innerWidth * 0.45 &&
                            rect.top > window.innerHeight * 0.72 &&
                            /说点什么|发送|取消|\\d/.test(text);
                    })
                    .sort((a, b) => b.rect.bottom - a.rect.bottom || b.rect.width - a.rect.width);
                const bar = bars[0]?.element;
                if (!bar) return null;
                const selectors = {
                    like: '.like-wrapper',
                    favorite: '.collect-wrapper',
                    comment: '.chat-wrapper'
                };
                const target = bar.querySelector(selectors[action] || '');
                if (!target) return null;
                const rect = target.getBoundingClientRect();
                if (rect.width <= 8 || rect.height <= 8) return null;
                return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
            }""",
            action,
        )
        if isinstance(point, dict) and point.get("x") is not None and point.get("y") is not None:
            return {"x": float(point["x"]), "y": float(point["y"])}
    except Exception:
        pass
    order = {"like": 0, "favorite": 1, "comment": 2}.get(action)
    if order is None:
        return None
    try:
        point = await page.evaluate(
            """(order) => {
                const root = document.querySelector('.interaction-container') ||
                    document.querySelector('.note-detail-mask') ||
                    document.querySelector('.note-container');
                if (!root) return null;
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const nodes = Array.from(root.querySelectorAll('button, [role="button"], .like-wrapper, .collect-wrapper, .comment-wrapper, div, span'));
                const candidates = nodes
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const text = (element.innerText || element.textContent || '').trim();
                        const cls = String(element.className || '');
                        return { element, rect, text, cls };
                    })
                    .filter(({ rect, text, cls }) => {
                        if (rect.width < 18 || rect.height < 18 || rect.width > 170 || rect.height > 90) return false;
                        if (rect.left < width * 0.55 || rect.top < height * 0.62) return false;
                        if (rect.right > width * 0.92) return false;
                        const info = `${text} ${cls}`;
                        return /like|点赞|赞|collect|收藏|star|comment|评论|interaction|count|wrapper/i.test(info) ||
                            /^\\d+(\\.\\d+)?万?$/.test(text);
                    })
                    .map((item) => {
                        const { rect, text, cls } = item;
                        const x = rect.left + rect.width / 2;
                        const y = rect.top + rect.height / 2;
                        let roleScore = 0;
                        const info = `${text} ${cls}`;
                        if (/like|点赞|赞/i.test(info)) roleScore = 15;
                        if (/collect|收藏|star/i.test(info)) roleScore = 14;
                        if (/comment|评论/i.test(info)) roleScore = 13;
                        return { x, y, text, cls, roleScore, area: rect.width * rect.height };
                    })
                    .sort((a, b) => (a.y - b.y) || (a.x - b.x));
                const compact = [];
                for (const item of candidates) {
                    if (compact.some((old) => Math.abs(old.x - item.x) < 18 && Math.abs(old.y - item.y) < 18)) continue;
                    compact.push(item);
                }
                const byRole = compact.filter((item) => {
                    const info = `${item.text} ${item.cls}`;
                    if (order === 0) return /like|点赞|赞/i.test(info);
                    if (order === 1) return /collect|收藏|star/i.test(info);
                    return /comment|评论/i.test(info);
                }).sort((a, b) => b.roleScore - a.roleScore || b.area - a.area)[0];
                const picked = byRole || compact[order];
                return picked ? { x: picked.x, y: picked.y } : null;
            }""",
            order,
        )
        if isinstance(point, dict) and point.get("x") is not None and point.get("y") is not None:
            return {"x": float(point["x"]), "y": float(point["y"])}
    except Exception:
        pass
    return None


async def _xiaohongshu_is_action_active(page: Any, action: str, point: Dict[str, float]) -> bool:
    try:
        return bool(await page.evaluate(
            """({ action, x, y }) => {
                const element = document.elementFromPoint(x, y);
                if (!element) return false;
                if (action === 'follow') {
                    const target = element.closest('.note-detail-follow-btn, .follow-btn, button, [role="button"], div') || element;
                    const text = (target.innerText || target.textContent || '').trim();
                    return /已关注|互相关注/.test(text);
                }
                if (action === 'like') {
                    const target = element.closest('.like-wrapper') ||
                        element.closest('.like') ||
                        element.closest('[class*="like"]') ||
                        element;
                    const useHref = target.querySelector('use')?.getAttribute('href') ||
                        target.querySelector('use')?.getAttribute('xlink:href') ||
                        '';
                    if (/#liked\\b/i.test(useHref)) return true;
                    if (/#like\\b/i.test(useHref)) return false;
                    const style = window.getComputedStyle(target);
                    const childStyle = window.getComputedStyle(target.querySelector('svg, path, use') || target);
                    const info = [
                        target.getAttribute('aria-label') || '',
                        target.getAttribute('fill') || '',
                        style.color || '',
                        style.fill || '',
                        childStyle.color || '',
                        childStyle.fill || ''
                    ].join(' ');
                    return /liked|已赞|rgb\\(255,\\s*36,\\s*66\\)|rgb\\(255,\\s*45,\\s*85\\)|#ff2442|#ff2c55/i.test(info);
                }
                if (action === 'favorite') {
                    const target = element.closest('.collect-wrapper') ||
                        element.closest('.collect') ||
                        element.closest('[class*="collect"]') ||
                        element;
                    const useHref = target.querySelector('use')?.getAttribute('href') ||
                        target.querySelector('use')?.getAttribute('xlink:href') ||
                        '';
                    if (/#collected\\b/i.test(useHref)) return true;
                    if (/#collect\\b/i.test(useHref)) return false;
                    const style = window.getComputedStyle(target);
                    const childStyle = window.getComputedStyle(target.querySelector('svg, path, use') || target);
                    const info = [
                        target.getAttribute('aria-label') || '',
                        target.getAttribute('fill') || '',
                        style.color || '',
                        style.fill || '',
                        childStyle.color || '',
                        childStyle.fill || ''
                    ].join(' ');
                    return /collected|已收藏|rgb\\(255,\\s*193,\\s*7\\)|rgb\\(255,\\s*189,\\s*46\\)|#ffc107|#ffbd2e/i.test(info);
                }
                const target = element.closest('.comment-wrapper, [role="button"], button, div') || element;
                const fragments = [];
                for (let current = target, depth = 0; current && depth < 4; current = current.parentElement, depth += 1) {
                    if (current.tagName === 'BODY' || current.tagName === 'HTML') break;
                    const style = window.getComputedStyle(current);
                    fragments.push([
                        current.getAttribute('class') || '',
                        current.getAttribute('aria-label') || '',
                        current.getAttribute('fill') || '',
                        current.textContent || '',
                        style.color || '',
                        style.fill || '',
                        style.backgroundColor || ''
                    ].join(' '));
                    if ((current.getAttribute('class') || '').includes('interaction-container')) break;
                }
                const info = fragments.join(' ');
                return /active|selected|liked|collected|已赞|已收藏|rgb\\(255,\\s*36,\\s*66\\)|rgb\\(255,\\s*45,\\s*85\\)|#ff2442|#ff2c55/i.test(info);
            }""",
            {"action": action, "x": point["x"], "y": point["y"]},
        ))
    except Exception:
        return False


async def _click_xiaohongshu_action(page: Any, action: str) -> bool:
    point = await _find_xiaohongshu_interaction_point(page, action)
    if not point:
        return False
    if await _xiaohongshu_is_action_active(page, action, point):
        return False
    await _human_delay(page, 250, 1100)
    await page.mouse.click(point["x"], point["y"])
    await _human_delay(page, 900, 2200)
    if action == "comment":
        return True
    if action in {"like", "favorite"} and not await _xiaohongshu_is_action_active(page, action, point):
        try:
            await page.evaluate(
                """({ x, y }) => {
                    const target = document.elementFromPoint(x, y);
                    if (!target) return false;
                    target.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, clientX: x, clientY: y }));
                    target.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, clientX: x, clientY: y }));
                    target.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, clientX: x, clientY: y }));
                    target.dispatchEvent(new MouseEvent('click', { bubbles: true, clientX: x, clientY: y }));
                    return true;
                }""",
                {"x": point["x"], "y": point["y"]},
            )
            await _human_delay(page, 700, 1700)
        except Exception:
            pass
    if action == "follow":
        return await _xiaohongshu_is_action_active(page, action, point)
    if action in {"like", "favorite"}:
        return await _xiaohongshu_is_action_active(page, action, point)
    return True


async def _send_xiaohongshu_comment(page: Any, text: str) -> bool:
    try:
        input_point = await page.evaluate(
            """() => {
                const bars = Array.from(document.querySelectorAll('.interactions.engage-bar, .engage-bar-container, .engage-bar'))
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const text = (element.innerText || element.textContent || '').trim();
                        return { element, rect, text };
                    })
                    .filter(({ rect, text }) => rect.width > 260 &&
                        rect.height > 30 &&
                        rect.left > window.innerWidth * 0.45 &&
                        rect.top > window.innerHeight * 0.72 &&
                        /说点什么/.test(text))
                    .sort((a, b) => b.rect.bottom - a.rect.bottom || b.rect.width - a.rect.width);
                const bar = bars[0]?.element;
                if (!bar) return null;
                const target = bar.querySelector('.content-edit, .inner, [contenteditable="true"], textarea, input');
                if (!target) return null;
                const rect = target.getBoundingClientRect();
                if (rect.width <= 20 || rect.height <= 16) return null;
                return { x: rect.left + Math.min(rect.width / 2, 70), y: rect.top + rect.height / 2 };
            }"""
        )
        if not input_point:
            return False
        await _human_delay(page, 300, 1200)
        await page.mouse.click(float(input_point["x"]), float(input_point["y"]))
        await _human_delay(page, 450, 1300)
        await page.keyboard.type(text, delay=_typing_delay())
        await _human_delay(page, 500, 1500)
        send_point = await page.evaluate(
            """() => {
                const bars = Array.from(document.querySelectorAll('.interactions.engage-bar, .engage-bar-container, .engage-bar'))
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const text = (element.innerText || element.textContent || '').trim();
                        return { element, rect, text };
                    })
                    .filter(({ rect, text }) => rect.width > 260 &&
                        rect.height > 30 &&
                        rect.left > window.innerWidth * 0.45 &&
                        rect.top > window.innerHeight * 0.72 &&
                        /发送/.test(text))
                    .sort((a, b) => b.rect.bottom - a.rect.bottom || b.rect.width - a.rect.width);
                const root = bars[0]?.element || document;
                const candidates = Array.from(root.querySelectorAll('button, [role="button"], div, span'))
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const text = (element.innerText || element.textContent || '').trim();
                        return { element, rect, text };
                    })
                    .filter(({ rect, text }) => text === '发送' && rect.width > 10 && rect.height > 10)
                    .sort((a, b) => b.rect.left - a.rect.left || b.rect.top - a.rect.top);
                const target = candidates[0];
                if (!target) return null;
                return {
                    x: target.rect.left + target.rect.width / 2,
                    y: target.rect.top + target.rect.height / 2
                };
            }"""
        )
        sent = False
        if send_point:
            await _human_delay(page, 250, 1000)
            await page.mouse.click(float(send_point["x"]), float(send_point["y"]))
            sent = True
        else:
            await _human_delay(page, 250, 1000)
            await page.keyboard.press("Enter")
            sent = True
        await _human_delay(page, 1200, 2800)
        return bool(sent)
    except Exception:
        return False


async def _browse_xiaohongshu_comments(page: Any) -> bool:
    try:
        point = await _find_xiaohongshu_interaction_point(page, "comment")
        if point:
            await _human_delay(page, 250, 1000)
            await page.mouse.click(point["x"], point["y"])
            await _human_delay(page, 900, 1800)
        for _ in range(random.randint(1, 3)):
            await page.mouse.wheel(0, random.randint(260, 760))
            await _human_delay(page, 900, 2200)
        return True
    except Exception:
        return False


async def _assist_xiaohongshu_actions(page: Any, rules: Dict[str, Any], counts: Dict[str, int], record_id: str = "") -> None:
    active_stage = str(rules.get("active_stage") or "1_3")
    stage_rule = _stage_rule_for_platform(rules, "xiaohongshu", active_stage)
    suggestions = stage_rule.get("suggestions") or rules.get("suggestions") or {}
    probabilities = stage_rule.get("probabilities") or rules.get("probabilities") or {}

    if suggestions.get("like") and _should_act(probabilities.get("like")):
        if await _click_xiaohongshu_action(page, "like"):
            counts["like"] = counts.get("like", 0) + 1
            _persist_action_counts(record_id, counts)

    if suggestions.get("favorite") and _should_act(probabilities.get("favorite")):
        if await _click_xiaohongshu_action(page, "favorite"):
            counts["favorite"] = counts.get("favorite", 0) + 1
            _persist_action_counts(record_id, counts)

    if suggestions.get("follow") and _should_act(probabilities.get("follow")):
        if await _click_xiaohongshu_action(page, "follow"):
            counts["follow"] = counts.get("follow", 0) + 1
            _persist_action_counts(record_id, counts)

    comment_text = _choose_comment(rules)
    commented = False
    if comment_text and suggestions.get("comment") and _should_act(probabilities.get("comment")):
        if await _send_xiaohongshu_comment(page, comment_text):
            counts["comment"] = counts.get("comment", 0) + 1
            _persist_action_counts(record_id, counts)
            commented = True

    if not commented and suggestions.get("browse_comment") and _should_act(probabilities.get("browse_comment")):
        await _browse_xiaohongshu_comments(page)


async def _search_kuaishou_keyword(page: Any, keyword: str, record_id: str = "") -> bool:
    search_url = PLATFORM_SEARCH_URLS["kuaishou"].format(keyword=quote(keyword))
    try:
        await _goto_with_retry(page, search_url, record_id=record_id, wait_until="domcontentloaded", timeout=60000, attempts=3)
    except Exception as exc:
        if "kuaishou.com" not in str(getattr(page, "url", "")):
            logger.warning(f"[AccountWarmup] kuaishou search failed, fallback to home record={record_id}: {exc}")
            await _goto_with_retry(
                page,
                PLATFORM_HOME_URLS["kuaishou"],
                record_id=record_id,
                wait_until="domcontentloaded",
                timeout=60000,
                attempts=2,
            )
        else:
            logger.warning(f"[AccountWarmup] kuaishou search goto aborted but page is alive record={record_id}: {exc}")
    await _human_delay(page, 3500, 7200)
    if await _kuaishou_abnormal_page_reason(page):
        return False
    return "kuaishou.com" in str(getattr(page, "url", ""))


async def _is_kuaishou_login_required(page: Any) -> bool:
    try:
        url = str(getattr(page, "url", "") or "").lower()
        if "login" in url and "kuaishou.com" in url:
            return True
        body = await page.locator("body").inner_text(timeout=2500)
        markers = [
            "登录即可享受",
            "登录后查看更多",
            "扫码登录",
            "验证码登录",
            "立即登录",
            "请先登录",
            "登录",
        ]
        return any(marker in body for marker in markers)
    except Exception:
        return False


async def _kuaishou_abnormal_page_reason(page: Any) -> str:
    try:
        url = str(getattr(page, "url", "") or "")
        if "kuaishou.com" not in url:
            return f"快手页面跳转到非快手地址：{url}"
        if "login" in url.lower():
            return "快手页面跳转到登录地址，登录状态可能已失效"
        body = await page.locator("body").inner_text(timeout=2500)
        compact = " ".join(str(body or "").split())
        if "404 Not Found" in compact and "nginx" in compact:
            return "快手返回 nginx 404 页面，当前入口或页面路径不可用"
        if "<h1>404 Not Found</h1>" in compact:
            return "快手返回 404 页面，当前入口或页面路径不可用"
        if any(marker in compact for marker in ("登录即可享受", "登录后查看更多", "扫码登录", "验证码登录", "立即登录", "请先登录")):
            return "快手页面要求重新登录，登录状态可能已失效"
        if "访问过于频繁" in compact or "操作过于频繁" in compact or "安全验证" in compact:
            return "快手触发访问限制或安全验证，需要人工检查"
    except Exception:
        return ""
    return ""


async def _confirm_kuaishou_login_ready(page: Any, keyword: str, record_id: str = "") -> bool:
    if not await _kuaishou_abnormal_page_reason(page):
        return True
    logger.warning(f"[AccountWarmup] kuaishou login prompt detected, retrying main-site hydrate record={record_id}")
    for attempt in range(2):
        try:
            await page.wait_for_timeout(5000 + attempt * 3000)
            if not await _kuaishou_abnormal_page_reason(page):
                return True
            await _search_kuaishou_keyword(page, keyword, record_id=record_id)
            await page.wait_for_timeout(6000)
            if not await _kuaishou_abnormal_page_reason(page):
                return True
        except Exception as exc:
            logger.warning(f"[AccountWarmup] kuaishou login recheck failed record={record_id} attempt={attempt + 1}: {exc}")
    return False


async def _kuaishou_video_signature(page: Any) -> str:
    try:
        return str(await page.evaluate(
            """() => {
                const video = document.querySelector('video');
                const src = video ? (video.currentSrc || video.src || '') : '';
                const poster = video ? (video.poster || '') : '';
                const title = document.title || '';
                const canonical = document.querySelector('link[rel="canonical"]')?.href || '';
                return [location.href.split('#')[0], canonical, src, poster, title].join('|');
            }"""
        ) or "")
    except Exception:
        return str(getattr(page, "url", "") or "")


async def _kuaishou_video_playback_info(page: Any) -> Dict[str, Any]:
    try:
        info = await page.evaluate(
            """() => {
                const video = document.querySelector('video');
                if (!video) return {};
                const finite = (value) => Number.isFinite(value) && value >= 0 ? Math.round(value * 10) / 10 : 0;
                return {
                    current_time: finite(video.currentTime),
                    duration: finite(video.duration),
                    paused: Boolean(video.paused),
                    ended: Boolean(video.ended),
                    src: video.currentSrc || video.src || ''
                };
            }"""
        )
        return info if isinstance(info, dict) else {}
    except Exception:
        return {}


async def _disable_kuaishou_continuous_play(page: Any) -> bool:
    try:
        state = await page.evaluate(
            """() => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.visibility !== 'hidden' && style.display !== 'none' &&
                        Number(style.opacity || 1) > 0 && rect.width >= 12 && rect.height >= 12 &&
                        rect.bottom > 0 && rect.right > 0 && rect.top < height && rect.left < width;
                };
                const containers = Array.from(document.querySelectorAll('.auto-play-btn, .hover-tip.autoPlay, div, span'))
                    .filter(visible)
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const text = (element.innerText || element.textContent || '').trim();
                        const switchEl = element.matches('.toggle-switch') ? element : element.querySelector('.toggle-switch');
                        const className = String((switchEl || element).className || '');
                        return { element, switchEl, rect, text, className };
                    })
                    .filter((item) => item.text === '连播' && item.rect.left > width * 0.50 && item.rect.top > height * 0.70)
                    .sort((a, b) => a.rect.left - b.rect.left);
                const target = containers[0];
                if (!target) return { found: false, active: false, disabled: false };
                const active = /is-active|active|checked|on/i.test(target.className);
                const disabled = /is-disabled|disabled/i.test(target.className);
                const rect = (target.switchEl || target.element).getBoundingClientRect();
                return {
                    found: true,
                    active,
                    disabled,
                    x: rect.left + rect.width / 2,
                    y: rect.top + rect.height / 2
                };
            }"""
        )
        if not isinstance(state, dict) or not state.get("found") or not state.get("active"):
            return False
        if state.get("disabled"):
            logger.info("[AccountWarmup] kuaishou continuous play is active but switch is disabled")
            return False
        await page.mouse.click(float(state.get("x") or 0), float(state.get("y") or 0))
        await _human_delay(page, 500, 1200)
        return True
    except Exception:
        return False


async def _kuaishou_current_video_seen(page: Any, seen_signatures: set[str]) -> bool:
    signature = await _kuaishou_video_signature(page)
    if not signature:
        signature = str(getattr(page, "url", "") or "")
    return bool(signature and signature in seen_signatures)


async def _record_kuaishou_current_view(
    page: Any,
    record_id: str,
    counts: Dict[str, int],
    seen_signatures: set[str],
    *,
    content_note: str,
) -> bool:
    signature = await _kuaishou_video_signature(page)
    if not signature:
        signature = str(getattr(page, "url", "") or "")
    playback = await _kuaishou_video_playback_info(page)
    return _record_kuaishou_view_signature(
        record_id,
        counts,
        seen_signatures,
        signature,
        content_note=content_note,
        playback=playback,
    )


def _record_kuaishou_view_signature(
    record_id: str,
    counts: Dict[str, int],
    seen_signatures: set[str],
    signature: str,
    *,
    content_note: str,
    playback: Optional[Dict[str, Any]] = None,
) -> bool:
    if not signature:
        return False
    if signature in seen_signatures:
        return False
    seen_signatures.add(signature)
    counts["view"] = counts.get("view", 0) + 1
    _update_record_fields(record_id, action_counts=counts, content_note=content_note)
    playback = playback or {}
    logger.info(
        f"[AccountWarmup] kuaishou view counted record={record_id} "
        f"view={counts.get('view', 0)} duration={playback.get('duration', 0)} "
        f"current={playback.get('current_time', 0)}"
    )
    return True


async def _watch_kuaishou_with_view_tracking(
    page: Any,
    *,
    seconds: int,
    record_id: str,
    counts: Dict[str, int],
    seen_signatures: set[str],
    qualified_watch_seconds: int,
    keyword: str,
    blocked_keyword: str = "",
) -> int:
    await _disable_kuaishou_continuous_play(page)
    current_signature = await _kuaishou_video_signature(page)
    current_playback = await _kuaishou_video_playback_info(page)
    current_watched = 0
    counted_views = 0

    async def finish_segment(signature: str, watched: int, playback: Dict[str, Any]) -> None:
        nonlocal counted_views
        if not signature:
            return
        duration = playback.get("duration", 0)
        if watched < qualified_watch_seconds:
            _update_record_fields(
                record_id,
                content_note=f"当前快手视频仅停留 {watched} 秒，低于有效门槛 {qualified_watch_seconds} 秒，未计入浏览",
            )
            return
        prefix = f"命中黑名单「{blocked_keyword}」，" if blocked_keyword else f"关键词「{keyword}」，"
        counted = _record_kuaishou_view_signature(
            record_id,
            counts,
            seen_signatures,
            signature,
            content_note=(
                f"{prefix}已观看 {watched} 秒"
                f"{f'，视频时长约 {duration} 秒' if duration else ''}，"
                f"计入第 {counts.get('view', 0) + 1} 个快手浏览"
            ),
            playback=playback,
        )
        if counted:
            counted_views += 1

    for elapsed in range(max(0, seconds)):
        await page.wait_for_timeout(1000)
        current_watched += 1
        if elapsed == max(0, seconds) // 2:
            try:
                size = page.viewport_size or {"width": 1280, "height": 720}
                await page.mouse.move(
                    random.randint(int(size["width"] * 0.25), int(size["width"] * 0.78)),
                    random.randint(int(size["height"] * 0.22), int(size["height"] * 0.78)),
                    steps=random.randint(4, 12),
                )
            except Exception:
                pass
        next_signature = await _kuaishou_video_signature(page)
        if next_signature and current_signature and next_signature != current_signature:
            await finish_segment(current_signature, current_watched, current_playback)
            current_signature = next_signature
            current_playback = await _kuaishou_video_playback_info(page)
            current_watched = 0
        elif next_signature and not current_signature:
            current_signature = next_signature
            current_playback = await _kuaishou_video_playback_info(page)
            current_watched = 0

    latest_playback = await _kuaishou_video_playback_info(page)
    await finish_segment(current_signature, current_watched, latest_playback or current_playback)
    return counted_views


async def _close_kuaishou_comment_panel(page: Any) -> None:
    """Close Kuaishou's side comment panel so next-video actions target the video."""
    try:
        panel_open = bool(await page.evaluate(
            """() => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.visibility !== 'hidden' && style.display !== 'none' &&
                        Number(style.opacity || 1) > 0 && rect.width >= 20 && rect.height >= 20 &&
                        rect.bottom > 0 && rect.right > 0;
                };
                return Array.from(document.querySelectorAll(
                    '.sidebar.isExpand .comment-side, .comment-side, [class*="comment"] input[placeholder*="说点什么"], input[placeholder*="说点什么"]'
                )).some((element) => {
                    if (!visible(element)) return false;
                    const rect = element.getBoundingClientRect();
                    return rect.left > width * 0.48 || rect.width > width * 0.24;
                });
            }"""
        ))
        if not panel_open:
            return
        close_point = await page.evaluate(
            """() => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.visibility !== 'hidden' && style.display !== 'none' &&
                        Number(style.opacity || 1) > 0 && rect.width >= 10 && rect.height >= 10 &&
                        rect.bottom > 0 && rect.right > 0 && rect.top < height && rect.left < width;
                };
                const textMatches = /关闭|收起|返回|×|X/;
                const candidates = Array.from(document.querySelectorAll('button, [role="button"], svg, span, div'))
                    .filter(visible)
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const text = [
                            element.getAttribute('aria-label') || '',
                            element.getAttribute('title') || '',
                            element.innerText || element.textContent || '',
                            String(element.className || '')
                        ].join(' ');
                        return { element, rect, text };
                    })
                    .filter(({ rect, text }) => {
                        if (rect.left < width * 0.56 || rect.top > height * 0.35) return false;
                        return textMatches.test(text) || /close|collapse|back/i.test(text);
                    })
                    .sort((a, b) => a.rect.top - b.rect.top || b.rect.right - a.rect.right);
                const target = candidates[0]?.element;
                if (!target) return null;
                const rect = target.getBoundingClientRect();
                return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
            }"""
        )
        if isinstance(close_point, dict) and close_point.get("x") is not None and close_point.get("y") is not None:
            await page.mouse.click(float(close_point["x"]), float(close_point["y"]))
            await _human_delay(page, 500, 1200)
        await page.keyboard.press("Escape")
        await _human_delay(page, 300, 900)
    except Exception:
        pass


async def _is_kuaishou_video_page(page: Any) -> bool:
    try:
        url = str(getattr(page, "url", "") or "")
        if any(fragment in url for fragment in ("/short-video/", "/photo/", "/detail/", "photoId=", "/video/")):
            return True
        return bool(await page.evaluate(
            """() => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const video = document.querySelector('video');
                if (video) {
                    const rect = video.getBoundingClientRect();
                    if (rect.width > width * 0.20 && rect.height > height * 0.35) return true;
                }
                return false;
            }"""
        ))
    except Exception:
        return False


async def _collect_kuaishou_video_links(page: Any) -> List[str]:
    try:
        links = await page.evaluate(
            """() => {
                const isVideoUrl = (raw) => /\/(short-video|photo|video|detail)\//.test(raw || '') || /[?&]photoId=/.test(raw || '');
                const normalize = (raw) => {
                    try { return new URL(raw, location.origin).toString(); } catch (_) { return ''; }
                };
                const urls = [];
                const seen = new Set();
                const add = (raw) => {
                    if (!isVideoUrl(raw)) return;
                    const url = normalize(raw);
                    if (!url || seen.has(url)) return;
                    seen.add(url);
                    urls.push(url);
                };
                for (const a of Array.from(document.querySelectorAll('a[href]'))) {
                    const rect = a.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0) continue;
                    const href = a.getAttribute('href') || '';
                    add(href);
                }
                if (urls.length > 0) return urls;
                for (const video of Array.from(document.querySelectorAll('video'))) {
                    let node = video;
                    for (let depth = 0; node && depth < 8; depth += 1, node = node.parentElement) {
                        if (node.tagName === 'A') {
                            add(node.getAttribute('href') || '');
                            break;
                        }
                    }
                }
                return urls;
            }"""
        )
        return [str(item) for item in links if str(item).startswith("http")]
    except Exception:
        return []


async def _open_kuaishou_video_from_search(page: Any, offset: int = 0, record_id: str = "") -> bool:
    try:
        links = await _collect_kuaishou_video_links(page)
        if links:
            target = links[min(max(offset, 0), len(links) - 1)]
            await _goto_with_retry(page, target, record_id=record_id, wait_until="domcontentloaded", timeout=45000, attempts=2)
            await _human_delay(page, 2600, 5600)
            if await _is_kuaishou_video_page(page):
                return True
    except Exception:
        pass

    try:
        targets = await page.evaluate(
            """() => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.visibility !== 'hidden' && style.display !== 'none' &&
                        Number(style.opacity || 1) > 0 && rect.width > 80 && rect.height > 80;
                };
                const items = Array.from(document.querySelectorAll('a, div, section, li'))
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const text = (element.innerText || element.textContent || '').trim();
                        const href = element.getAttribute && (element.getAttribute('href') || '');
                        const media = element.querySelector && element.querySelector('video, img[src], canvas');
                        return { element, rect, text, href, hasMedia: Boolean(media) };
                    })
                    .filter((item) => {
                        const { element, rect, text, href, hasMedia } = item;
                        if (!visible(element)) return false;
                        if (rect.left < width * 0.06 || rect.left > width * 0.88) return false;
                        if (rect.top < height * 0.14 || rect.top > height * 0.94) return false;
                        const looksLikeVideo = /\/(short-video|photo|video|detail)\//.test(href) ||
                            /[?&]photoId=/.test(href) || hasMedia || /\d{1,2}:\d{2}/.test(text);
                        return looksLikeVideo;
                    })
                    .sort((a, b) => (a.rect.top - b.rect.top) || (a.rect.left - b.rect.left));
                return items.slice(0, 10).map((item) => {
                    const rect = item.rect;
                    return {
                        x: Math.max(8, Math.min(width - 8, rect.left + Math.min(rect.width * 0.5, 180))),
                        y: Math.max(8, Math.min(height - 8, rect.top + Math.min(rect.height * 0.42, 150))),
                    };
                });
            }"""
        )
        targets = targets or []
        start_index = min(max(offset, 0), max(0, len(targets) - 1))
        for point in targets[start_index:]:
            await _human_delay(page, 350, 1100)
            await page.mouse.move(float(point["x"]), float(point["y"]))
            await _human_delay(page, 150, 500)
            await page.mouse.click(float(point["x"]), float(point["y"]))
            await _human_delay(page, 2600, 5600)
            if await _is_kuaishou_video_page(page):
                return True
    except Exception:
        pass
    return await _is_kuaishou_video_page(page)


async def _advance_kuaishou_video(page: Any) -> bool:
    before = await _kuaishou_video_signature(page)
    await _close_kuaishou_comment_panel(page)

    async def changed() -> bool:
        await _human_delay(page, 1200, 2600)
        after = await _kuaishou_video_signature(page)
        return bool(after and after != before)

    try:
        next_point = await page.evaluate(
            """() => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.visibility !== 'hidden' && style.display !== 'none' &&
                        Number(style.opacity || 1) > 0 && rect.width >= 10 && rect.height >= 10 &&
                        rect.bottom > 0 && rect.right > 0 && rect.top < height && rect.left < width;
                };
                const selectors = [
                    '.hover-tip.nextVideo .next',
                    '.hover-tip.nextVideo',
                    '.next-btn .next',
                    '.next-btn [class*="next"]'
                ];
                for (const selector of selectors) {
                    const candidates = Array.from(document.querySelectorAll(selector))
                        .filter(visible)
                        .filter((element) => {
                            const rect = element.getBoundingClientRect();
                            return rect.left > width * 0.60 && rect.top > height * 0.20 && rect.top < height * 0.55;
                        })
                        .sort((a, b) => {
                            const ar = a.getBoundingClientRect();
                            const br = b.getBoundingClientRect();
                            return ar.top - br.top || br.left - ar.left;
                        });
                    const target = candidates[0];
                    if (target) {
                        const rect = target.getBoundingClientRect();
                        return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
                    }
                }
                return null;
            }"""
        )
        if isinstance(next_point, dict) and next_point.get("x") is not None and next_point.get("y") is not None:
            await page.mouse.move(float(next_point["x"]), float(next_point["y"]))
            await _human_delay(page, 120, 400)
            await page.mouse.click(float(next_point["x"]), float(next_point["y"]))
            if await changed():
                return True
    except Exception:
        pass

    try:
        video_point = await page.evaluate(
            """() => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const videos = Array.from(document.querySelectorAll('video'))
                    .map((element) => ({ element, rect: element.getBoundingClientRect() }))
                    .filter(({ rect }) => rect.width > width * 0.18 && rect.height > height * 0.30)
                    .sort((a, b) => (b.rect.width * b.rect.height) - (a.rect.width * a.rect.height));
                const target = videos[0]?.element;
                if (!target) return { x: width * 0.42, y: height * 0.52 };
                const rect = target.getBoundingClientRect();
                return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
            }"""
        )
        if isinstance(video_point, dict):
            await page.mouse.move(float(video_point.get("x") or 480), float(video_point.get("y") or 360))
            await page.mouse.click(float(video_point.get("x") or 480), float(video_point.get("y") or 360))
            await _human_delay(page, 250, 700)
    except Exception:
        pass
    for action in ("ArrowDown", "PageDown"):
        try:
            await page.keyboard.press(action)
            if await changed():
                return True
        except Exception:
            pass
    try:
        for _ in range(2):
            await _close_kuaishou_comment_panel(page)
            await page.mouse.wheel(0, random.randint(900, 1500))
            if await changed():
                return True
        return False
    except Exception:
        return False


async def _find_kuaishou_follow_point(page: Any) -> Optional[Dict[str, float]]:
    try:
        point = await page.evaluate(
            """() => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.visibility !== 'hidden' && style.display !== 'none' &&
                        Number(style.opacity || 1) > 0 && rect.width >= 6 && rect.height >= 6 &&
                        rect.bottom > 0 && rect.right > 0 && rect.top < height && rect.left < width;
                };
                const candidates = Array.from(document.querySelectorAll(
                    '.video-interact-panel .header .btn, .video-interact-panel .hover-tip.openPhotoSide .btn, .header .btn, .hover-tip.openPhotoSide .btn'
                ))
                    .filter(visible)
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const style = window.getComputedStyle(element);
                        const root = element.closest('.header, .hover-tip.openPhotoSide') || element;
                        const text = [
                            root.innerText || root.textContent || '',
                            element.getAttribute('aria-label') || '',
                            element.getAttribute('title') || '',
                            element.getAttribute('class') || '',
                            style.backgroundColor || '',
                            style.color || '',
                        ].join(' ');
                        return { element, rect, text };
                    })
                    .filter(({ rect, text }) => {
                        const inAvatarArea = rect.left > width * 0.60 &&
                            rect.top > height * 0.30 &&
                            rect.top < height * 0.55 &&
                            rect.width <= 60 &&
                            rect.height <= 40;
                        const looksLikeFollow = /关注|follow|rgb\\(254,\\s*54,\\s*102\\)|rgb\\(255,\\s*36,\\s*66\\)|#fe3666|#ff2442/i.test(text);
                        return inAvatarArea && looksLikeFollow;
                    })
                    .sort((a, b) => {
                        const ar = a.rect;
                        const br = b.rect;
                        return ar.top - br.top || br.left - ar.left;
                    });
                const target = candidates[0]?.element;
                if (!target) return null;
                const rect = target.getBoundingClientRect();
                return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
            }"""
        )
        if isinstance(point, dict) and point.get("x") is not None and point.get("y") is not None:
            return {"x": float(point["x"]), "y": float(point["y"])}
    except Exception:
        pass
    return None


async def _find_kuaishou_action_point(page: Any, action: str) -> Optional[Dict[str, float]]:
    if action == "follow":
        point = await _find_kuaishou_follow_point(page)
        if point:
            return point

    selector_map = {
        "like": [
            ".video-interact-panel .hover-tip.like .like-btn",
            ".video-interact-panel .hover-tip.like",
            ".video-interact-panel .photo-btns .like-btn",
        ],
        "favorite": [
            ".video-interact-panel .hover-tip.favorite .star",
            ".video-interact-panel .hover-tip.favorite",
            ".video-interact-panel .photo-btns .star",
        ],
        "comment": [
            ".video-interact-panel .hover-tip.commentPanel .comment",
            ".video-interact-panel .hover-tip.commentPanel",
            ".video-interact-panel .photo-btns .comment",
        ],
        "follow": [
            ".video-interact-panel .hover-tip.follow .btn",
            ".video-interact-panel .hover-tip.follow",
        ],
    }
    selectors = selector_map.get(action) or []
    try:
        point = await page.evaluate(
            """({ selectors }) => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.visibility !== 'hidden' && style.display !== 'none' &&
                        Number(style.opacity || 1) > 0 && rect.width >= 12 && rect.height >= 12 &&
                        rect.bottom > 0 && rect.right > 0 && rect.top < height && rect.left < width;
                };
                for (const selector of selectors) {
                    const candidates = Array.from(document.querySelectorAll(selector))
                        .filter(visible)
                        .filter((element) => {
                            const rect = element.getBoundingClientRect();
                            return rect.left > width * 0.65 && rect.top > height * 0.18;
                        })
                        .sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
                    const target = candidates[0];
                    if (target) {
                        const icon = Array.from(target.querySelectorAll('svg'))
                            .filter(visible)
                            .sort((a, b) => b.getBoundingClientRect().width * b.getBoundingClientRect().height -
                                a.getBoundingClientRect().width * a.getBoundingClientRect().height)[0];
                        const rect = (icon || target).getBoundingClientRect();
                        return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
                    }
                }
                return null;
            }""",
            {"selectors": selectors},
        )
        if isinstance(point, dict) and point.get("x") is not None and point.get("y") is not None:
            return {"x": float(point["x"]), "y": float(point["y"])}
    except Exception:
        pass
    return None


async def _kuaishou_action_state(page: Any, action: str) -> Dict[str, Any]:
    if action == "follow":
        try:
            state = await page.evaluate(
                """() => {
                    const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                    const height = window.innerHeight || document.documentElement.clientHeight || 720;
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.visibility !== 'hidden' && style.display !== 'none' &&
                            Number(style.opacity || 1) > 0 && rect.width >= 6 && rect.height >= 6 &&
                            rect.bottom > 0 && rect.right > 0 && rect.top < height && rect.left < width;
                    };
                    const followButtons = Array.from(document.querySelectorAll(
                        '.video-interact-panel .header .btn, .video-interact-panel .hover-tip.openPhotoSide .btn, .header .btn, .hover-tip.openPhotoSide .btn'
                    ))
                        .filter(visible)
                        .map((element) => {
                            const rect = element.getBoundingClientRect();
                            const style = window.getComputedStyle(element);
                            const root = element.closest('.header, .hover-tip.openPhotoSide') || element;
                            const text = [
                                root.innerText || root.textContent || '',
                                element.getAttribute('aria-label') || '',
                                element.getAttribute('title') || '',
                                element.getAttribute('class') || '',
                                style.backgroundColor || '',
                                style.color || '',
                            ].join(' ');
                            const inAvatarArea = rect.left > width * 0.60 &&
                                rect.top > height * 0.30 &&
                                rect.top < height * 0.55 &&
                                rect.width <= 60 &&
                                rect.height <= 40;
                            const looksLikeFollow = /关注|follow|rgb\\(254,\\s*54,\\s*102\\)|rgb\\(255,\\s*36,\\s*66\\)|#fe3666|#ff2442/i.test(text);
                            return {
                                visible: inAvatarArea && looksLikeFollow,
                                x: rect.left + rect.width / 2,
                                y: rect.top + rect.height / 2,
                                text,
                                className: element.getAttribute('class') || '',
                            };
                        })
                        .filter((item) => item.visible);
                    if (followButtons[0]) {
                        return { found: true, active: false, x: followButtons[0].x, y: followButtons[0].y, info: followButtons[0].text };
                    }
                    const bodyText = document.body.innerText || '';
                    const followedText = /已关注|互相关注|取消关注/.test(bodyText);
                    return { found: followedText, active: true, info: followedText ? '已关注' : '未发现关注按钮，按已关注或不可关注处理' };
                }"""
            )
            return state if isinstance(state, dict) else {"found": False, "active": False}
        except Exception:
            return {"found": False, "active": False}

    selector_map = {
        "like": [
            ".video-interact-panel .hover-tip.like .like-btn",
            ".video-interact-panel .hover-tip.like",
            ".video-interact-panel .photo-btns .like-btn",
        ],
        "favorite": [
            ".video-interact-panel .hover-tip.favorite .star",
            ".video-interact-panel .hover-tip.favorite",
            ".video-interact-panel .photo-btns .star",
        ],
        "comment": [
            ".video-interact-panel .hover-tip.commentPanel .comment",
            ".video-interact-panel .hover-tip.commentPanel",
            ".video-interact-panel .photo-btns .comment",
        ],
        "follow": [
            ".video-interact-panel .hover-tip.follow .btn",
            ".video-interact-panel .hover-tip.follow",
        ],
    }
    selectors = selector_map.get(action) or []
    try:
        state = await page.evaluate(
            """({ action, selectors }) => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.visibility !== 'hidden' && style.display !== 'none' &&
                        Number(style.opacity || 1) > 0 && rect.width >= 8 && rect.height >= 8 &&
                        rect.bottom > 0 && rect.right > 0 && rect.top < height && rect.left < width;
                };
                const pick = () => {
                    for (const selector of selectors) {
                        const candidates = Array.from(document.querySelectorAll(selector))
                            .filter(visible)
                            .filter((element) => {
                                const rect = element.getBoundingClientRect();
                                return rect.left > width * 0.65 && rect.top > height * 0.18;
                            })
                            .sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
                        if (candidates[0]) return candidates[0];
                    }
                    return null;
                };
                const element = pick();
                const commentOpen = Boolean(document.querySelector(
                    '.sidebar.isExpand .comment-side, .comment-side input[placeholder*="说点什么"], input[placeholder*="说点什么"]'
                ));
                const panelText = Array.from(document.querySelectorAll('.video-interact-panel'))
                    .map((node) => (node.innerText || ''))
                    .join(' ');
                if (!element) {
                    return {
                        found: false,
                        active: action === 'comment' ? commentOpen : action === 'follow' && /已关注|互相关注|取消关注/.test(panelText),
                        commentOpen,
                    };
                }
                const root = element.closest('.hover-tip') || element;
                const rect = element.getBoundingClientRect();
                const svg = root.querySelector('svg');
                const path = root.querySelector('path');
                const svgStyle = svg ? window.getComputedStyle(svg) : null;
                const pathStyle = path ? window.getComputedStyle(path) : null;
                const info = [
                    root.getAttribute('class') || '',
                    root.innerText || '',
                    svg ? svg.getAttribute('class') || '' : '',
                    path ? path.getAttribute('fill') || '' : '',
                    window.getComputedStyle(root).color || '',
                    svgStyle ? svgStyle.color || '' : '',
                    svgStyle ? svgStyle.fill || '' : '',
                    pathStyle ? pathStyle.color || '' : '',
                    pathStyle ? pathStyle.fill || '' : '',
                ].join(' ');
                let active = false;
                if (action === 'like') {
                    active = /已赞|已点赞|取消点赞|liked|active|selected|rgb\\(254,\\s*54,\\s*102\\)|rgb\\(255,\\s*36,\\s*66\\)|#fe3666|#ff2442/i.test(info);
                } else if (action === 'favorite') {
                    active = /收藏成功|已收藏|取消收藏|collected|active|selected|rgb\\(254,\\s*192,\\s*67\\)|rgb\\(255,\\s*198,\\s*10\\)|rgb\\(255,\\s*193,\\s*7\\)|#fec043|#ffc60a|#ffc107/i.test(info);
                } else if (action === 'follow') {
                    active = /已关注|互相关注|取消关注/.test(info) || /已关注|互相关注|取消关注/.test(panelText);
                } else if (action === 'comment') {
                    active = commentOpen;
                }
                return {
                    found: true,
                    active,
                    commentOpen,
                    x: rect.left + rect.width / 2,
                    y: rect.top + rect.height / 2,
                    text: (root.innerText || '').replace(/\\s+/g, ' ').trim(),
                    className: root.getAttribute('class') || '',
                    info,
                };
            }""",
            {"action": action, "selectors": selectors},
        )
        return state if isinstance(state, dict) else {"found": False, "active": False}
    except Exception:
        return {"found": False, "active": False}


async def _click_kuaishou_action(page: Any, action: str) -> bool:
    before = await _kuaishou_action_state(page, action)
    if before.get("active"):
        return False
    point = await _find_kuaishou_action_point(page, action)
    if not point:
        return False
    await _human_delay(page, 250, 1100)
    try:
        await page.mouse.click(point["x"], point["y"])
        await _human_delay(page, 900, 2200)
        after = await _kuaishou_action_state(page, action)
        if action == "follow":
            return bool(after.get("active"))
        return bool(after.get("active"))
    except Exception:
        return False


async def _browse_kuaishou_comments(page: Any) -> bool:
    try:
        if not (await _kuaishou_action_state(page, "comment")).get("commentOpen"):
            if not await _click_kuaishou_action(page, "comment"):
                return False
        for _ in range(random.randint(1, 3)):
            await page.mouse.wheel(0, random.randint(260, 760))
            await _human_delay(page, 900, 2200)
        return True
    except Exception:
        return False


async def _send_kuaishou_comment(page: Any, text: str) -> bool:
    try:
        if not (await _kuaishou_action_state(page, "comment")).get("commentOpen"):
            if not await _click_kuaishou_action(page, "comment"):
                return False
            await _human_delay(page, 700, 1600)
        input_point = await page.evaluate(
            """() => {
                const selectors = [
                    '.comment-input input[placeholder*="说点什么"]',
                    '.comment-input input[placeholder*="评论"]',
                    '.input-area input[placeholder*="说点什么"]',
                    'textarea[placeholder*="评论"]',
                    'input[placeholder*="评论"]',
                    'textarea[placeholder*="说点什么"]',
                    'input[placeholder*="说点什么"]',
                    '[contenteditable="true"]'
                ];
                const candidates = selectors
                    .flatMap((selector) => Array.from(document.querySelectorAll(selector)))
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const text = [
                            element.getAttribute('placeholder') || '',
                            element.getAttribute('aria-label') || '',
                            element.textContent || ''
                        ].join(' ');
                        return { element, rect, text };
                    })
                    .filter(({ rect, text }) => rect.width > 20 && rect.height > 12 && /评论|说点什么/.test(text))
                    .sort((a, b) => b.rect.bottom - a.rect.bottom || b.rect.width - a.rect.width);
                const target = candidates[0]?.element;
                if (!target) return null;
                const rect = target.getBoundingClientRect();
                return { x: rect.left + Math.min(rect.width / 2, 90), y: rect.top + rect.height / 2 };
            }"""
        )
        if not input_point:
            return False
        await _human_delay(page, 250, 1000)
        await page.mouse.click(float(input_point["x"]), float(input_point["y"]))
        await _human_delay(page, 450, 1300)
        await page.keyboard.type(text, delay=_typing_delay())
        await _human_delay(page, 500, 1500)
        sent = bool(await page.evaluate(
            """() => {
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.visibility !== 'hidden' && style.display !== 'none' &&
                        Number(style.opacity || 1) > 0 && rect.width > 8 && rect.height > 8;
                };
                const selectors = [
                    '.comment-input .send-btn',
                    '.input-area .send-btn',
                    '.send-btn',
                    'button',
                    '[role="button"]',
                    'div',
                    'span'
                ];
                const candidates = selectors.flatMap((selector) => Array.from(document.querySelectorAll(selector)))
                    .filter(visible)
                    .map((element) => {
                        const rect = element.getBoundingClientRect();
                        const text = (element.innerText || element.textContent || '').trim();
                        const cls = String(element.className || '');
                        return { element, rect, text, cls };
                    })
                    .filter(({ rect, text, cls }) => {
                        if (rect.left < window.innerWidth * 0.65 || rect.top < window.innerHeight * 0.70) return false;
                        return text === '发送' || /send-btn/i.test(cls);
                    })
                    .sort((a, b) => b.rect.left - a.rect.left || b.rect.bottom - a.rect.bottom);
                const target = candidates[0]?.element;
                if (!target) return false;
                target.click();
                return true;
            }"""
        ))
        await _human_delay(page, 1200, 2600)
        return bool(sent)
    except Exception:
        return False


async def _assist_kuaishou_actions(page: Any, rules: Dict[str, Any], counts: Dict[str, int], record_id: str = "") -> None:
    active_stage = str(rules.get("active_stage") or "1_3")
    stage_rule = _stage_rule_for_platform(rules, "kuaishou", active_stage)
    suggestions = stage_rule.get("suggestions") or rules.get("suggestions") or {}
    probabilities = stage_rule.get("probabilities") or rules.get("probabilities") or {}

    if suggestions.get("like") and _should_act(probabilities.get("like")):
        if await _click_kuaishou_action(page, "like"):
            counts["like"] = counts.get("like", 0) + 1
            _persist_action_counts(record_id, counts)

    if suggestions.get("favorite") and _should_act(probabilities.get("favorite")):
        if await _click_kuaishou_action(page, "favorite"):
            counts["favorite"] = counts.get("favorite", 0) + 1
            _persist_action_counts(record_id, counts)

    if suggestions.get("follow") and _should_act(probabilities.get("follow")):
        if await _click_kuaishou_action(page, "follow"):
            counts["follow"] = counts.get("follow", 0) + 1
            _persist_action_counts(record_id, counts)

    comment_text = _choose_comment(rules)
    commented = False
    if comment_text and suggestions.get("comment") and _should_act(probabilities.get("comment")):
        if await _send_kuaishou_comment(page, comment_text):
            counts["comment"] = counts.get("comment", 0) + 1
            _persist_action_counts(record_id, counts)
            commented = True

    if not commented and suggestions.get("browse_comment") and _should_act(probabilities.get("browse_comment")):
        await _browse_kuaishou_comments(page)


async def _assist_actions(
    page: Any,
    rules: Dict[str, Any],
    counts: Dict[str, int],
    record_id: str = "",
    account_id: str = "",
) -> None:
    active_stage = str(rules.get("active_stage") or "1_3")
    stage_rule = _stage_rule_for_platform(rules, "douyin", active_stage)
    suggestions = stage_rule.get("suggestions") or rules.get("suggestions") or {}
    probabilities = stage_rule.get("probabilities") or rules.get("probabilities") or {}
    await _dismiss_douyin_overlays(page)

    if suggestions.get("like") and _should_act(probabilities.get("like")):
        clicked = await _click_action_and_confirm(page, "like", 0.490)
        if clicked:
            counts["like"] = counts.get("like", 0) + 1
            _persist_action_counts(record_id, counts)

    if suggestions.get("favorite") and _should_act(probabilities.get("favorite")):
        clicked = await _click_action_and_confirm(page, "favorite", 0.687)
        if clicked:
            counts["favorite"] = counts.get("favorite", 0) + 1
            _persist_action_counts(record_id, counts)

    if suggestions.get("follow") and _should_act(probabilities.get("follow")):
        clicked = await _click_action_and_confirm(page, "follow", 0.417)
        if clicked:
            counts["follow"] = counts.get("follow", 0) + 1
            _persist_action_counts(record_id, counts)

    comment_text = _choose_comment(rules)
    commented = False
    comment_enabled = bool(comment_text and suggestions.get("comment"))
    comment_triggered = comment_enabled and _should_act(probabilities.get("comment"))
    if comment_enabled:
        _log_douyin_comment_stage(
            record_id,
            "probability_triggered",
            probability=probabilities.get("comment"),
            triggered=comment_triggered,
        )
    if comment_triggered:
        opened = await _open_comment_panel(page, record_id=record_id)
        _log_douyin_comment_stage(record_id, "panel_opened", opened=opened)
        if opened and await _send_comment_in_panel(
            page,
            comment_text,
            account_id=account_id,
            record_id=record_id,
        ):
            counts["comment"] = counts.get("comment", 0) + 1
            _persist_action_counts(record_id, counts)
            commented = True

    if not commented and suggestions.get("browse_comment") and _should_act(probabilities.get("browse_comment")):
        if await _open_comment_panel(page, record_id=record_id):
            for _ in range(random.randint(1, 3)):
                try:
                    await page.mouse.wheel(0, random.randint(260, 760))
                except Exception:
                    pass
                await _human_delay(page, 900, 2200)


async def _detect_phone_verification(page: Any) -> bool:
    """Detect if a phone verification popup is visible on the current page."""
    verification_keywords = [
        "手机验证", "短信验证", "安全验证", "验证手机号", "手机号验证",
        "verify", "verification", "phone",
    ]
    for keyword in verification_keywords:
        try:
            el = page.locator(f'text="{keyword}"').first
            if await el.count() > 0 and await el.is_visible():
                return True
        except Exception:
            continue

    # Check for verification input fields
    input_selectors = [
        'input[placeholder*="验证码"]',
        'input[placeholder*="短信"]',
        'input[placeholder*="手机号"]',
        'input[type="text"][maxlength="6"]',
        'input[type="text"][maxlength="4"]',
    ]
    for sel in input_selectors:
        try:
            inp = page.locator(sel).first
            if await inp.count() > 0 and await inp.is_visible():
                return True
        except Exception:
            continue

    return False


async def _wait_for_verification_passed(
    page: Any, record_id: str, deadline: float, check_interval: float = 5.0
) -> bool:
    """Poll until phone verification popup disappears or deadline exceeded."""
    while time.monotonic() < deadline:
        if _record_status(record_id) == "cancelled":
            return False
        try:
            if not await _detect_phone_verification(page):
                logger.info(f"[AccountWarmup] verification passed for record={record_id}")
                return True
        except Exception:
            pass
        _update_record_fields(
            record_id,
            content_note=f"检测到手机验证弹窗，已暂停养号，请手动完成验证（{int(deadline - time.monotonic())}秒后自动放弃）",
        )
        await asyncio.sleep(check_interval)
    return False


async def _check_and_handle_verification(
    page: Any, record_id: str, deadline: float
) -> None:
    """Check for phone verification after actions; pause and wait if detected."""
    try:
        if not await _detect_phone_verification(page):
            return
    except Exception:
        return

    logger.warning(f"[AccountWarmup] phone verification detected for record={record_id}, pausing...")
    _update_record_fields(
        record_id,
        status="phone_verification_required",
        summary="需要手机验证，养号已暂停",
        content_note="检测到手机验证弹窗，养号已暂停，请手动完成验证后自动恢复",
    )

    # Wait up to 5 minutes for user to complete verification
    verification_deadline = min(deadline, time.monotonic() + 300)
    passed = await _wait_for_verification_passed(page, record_id, verification_deadline)

    if passed:
        _update_record_fields(
            record_id,
            status="running",
            summary="自动辅助执行已恢复",
            content_note="手机验证已通过，养号自动恢复",
        )
    else:
        _update_record_fields(
            record_id,
            status="failed",
            summary="手机验证超时，养号已停止",
            content_note="手机验证等待超时，请重新开始养号",
            finished_at=_now(),
        )
        raise RuntimeError("手机验证等待超时，养号已停止")


async def _search_tiktok_keyword(page: Any, keyword: str, record_id: str = "") -> bool:
    search_url = PLATFORM_SEARCH_URLS["tiktok"].format(keyword=quote(keyword))
    try:
        await _goto_with_retry(
            page,
            search_url,
            record_id=record_id,
            wait_until="domcontentloaded",
            timeout=60000,
            attempts=3,
        )
    except Exception as exc:
        logger.warning(f"[AccountWarmup] tiktok search failed record={record_id}: {exc}")
        return False
    await _human_delay(page, 3500, 7200)
    return "tiktok.com" in str(getattr(page, "url", "") or "").lower()


async def _tiktok_has_auth_cookie(page: Any) -> bool:
    auth_cookie_names = {
        "sessionid",
        "sessionid_ss",
        "sid_tt",
        "sid_guard",
        "uid_tt",
        "uid_tt_ss",
        "sso_uid_tt",
        "sso_uid_tt_ss",
    }
    try:
        cookies = await page.context.cookies()
    except Exception:
        return False
    return any(
        str(cookie.get("name") or "") in auth_cookie_names
        and bool(cookie.get("value"))
        and "tiktok.com" in str(cookie.get("domain") or "")
        for cookie in cookies
    )


async def _tiktok_login_dom_state(page: Any) -> Dict[str, bool]:
    try:
        state = await page.evaluate(
            """() => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        Number(style.opacity || 1) > 0 && rect.width > 4 && rect.height > 4 &&
                        rect.bottom > 0 && rect.right > 0;
                };
                const firstVisible = (selectors) => selectors.some((selector) =>
                    Array.from(document.querySelectorAll(selector)).some(visible)
                );
                return {
                    profile: firstVisible([
                        '[data-e2e="profile-icon"]',
                        '[data-e2e="nav-profile"]',
                        '[data-e2e="profile-avatar"]',
                        'header a[href^="/@"] img',
                        'nav a[href^="/@"] img'
                    ]),
                    login_button: firstVisible([
                        '[data-e2e="top-login-button"]',
                        'button[data-e2e*="login"]',
                        'a[href*="/login"]'
                    ]),
                    login_form: firstVisible([
                        '[data-e2e="login-modal"]',
                        'form[action*="login"]',
                        'input[type="password"]',
                        'input[name="username"]'
                    ])
                };
            }"""
        )
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


async def _detect_tiktok_verification(page: Any) -> bool:
    try:
        detected = await page.evaluate(
            """() => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        Number(style.opacity || 1) > 0 && rect.width > 20 && rect.height > 20;
                };
                const selectors = [
                    'iframe[src*="captcha"]',
                    '[id*="captcha"]',
                    '[class*="captcha"]',
                    '[data-e2e*="captcha"]',
                    '[data-e2e*="verify"]'
                ];
                if (selectors.some((selector) => Array.from(document.querySelectorAll(selector)).some(visible))) {
                    return true;
                }
                const text = (document.body?.innerText || '').toLowerCase();
                return [
                    'verify to continue',
                    'security verification',
                    'drag the puzzle piece',
                    'complete the puzzle',
                    'please verify',
                    '安全验证',
                    '请完成验证',
                    '拖动滑块'
                ].some((marker) => text.includes(marker));
            }"""
        )
        return bool(detected)
    except Exception:
        return False


async def _check_and_handle_tiktok_verification(page: Any, record_id: str, deadline: float) -> None:
    if not await _detect_tiktok_verification(page):
        return
    verification_deadline = min(deadline, time.monotonic() + 300)
    _update_record_fields(
        record_id,
        status="running",
        summary="TikTok需要人工验证，养号已暂停",
        content_note="检测到TikTok安全验证，请在浏览器中手动完成，系统不会自动绕过",
    )
    while time.monotonic() < verification_deadline:
        if _record_status(record_id) == "cancelled":
            return
        await asyncio.sleep(5)
        if not await _detect_tiktok_verification(page):
            _update_record_fields(
                record_id,
                status="running",
                summary="TikTok验证已完成，养号继续运行",
                content_note="TikTok安全验证已通过，正在恢复浏览",
            )
            return
        remaining = max(0, int(verification_deadline - time.monotonic()))
        _update_record_fields(
            record_id,
            content_note=f"TikTok安全验证等待人工处理，剩余约 {remaining} 秒",
        )
    raise RuntimeError("TikTok安全验证等待超时，养号已停止")


async def _tiktok_abnormal_page_reason(page: Any) -> str:
    try:
        url = str(getattr(page, "url", "") or "")
        lower_url = url.lower()
        if "tiktok.com" not in lower_url:
            return f"TikTok页面跳转到非TikTok地址：{url}"
        if "/login" in lower_url:
            return "TikTok主站跳转到登录页，登录状态可能已失效"
        if await _detect_tiktok_verification(page):
            return "TikTok触发安全验证，需要人工处理"
        body = await page.locator("body").inner_text(timeout=2500)
        compact = " ".join(str(body or "").split()).lower()
        if any(
            marker in compact
            for marker in (
                "too many attempts",
                "too many requests",
                "something went wrong",
                "page not available",
                "not available in your region",
                "访问过于频繁",
                "操作过于频繁",
                "当前地区不可用",
            )
        ):
            return "TikTok页面异常、访问受限或当前地区不可用"
        dom_state = await _tiktok_login_dom_state(page)
        if dom_state.get("login_form"):
            return "TikTok主站显示登录窗口，登录状态可能已失效"
        if dom_state.get("login_button") and not dom_state.get("profile"):
            return "TikTok主站未识别到已登录账号"
    except Exception:
        return ""
    return ""


async def _confirm_tiktok_login_ready(page: Any, keyword: str, record_id: str = "") -> bool:
    if not await _tiktok_has_auth_cookie(page):
        return False
    for attempt in range(2):
        await _check_and_handle_tiktok_verification(page, record_id, time.monotonic() + 300)
        reason = await _tiktok_abnormal_page_reason(page)
        if not reason:
            return True
        logger.warning(
            f"[AccountWarmup] tiktok main-site login check failed record={record_id} "
            f"attempt={attempt + 1}: {reason}"
        )
        try:
            await _goto_with_retry(
                page,
                PLATFORM_HOME_URLS["tiktok"],
                record_id=record_id,
                wait_until="domcontentloaded",
                timeout=60000,
                attempts=2,
            )
            await _human_delay(page, 3500, 6500)
            await _search_tiktok_keyword(page, keyword, record_id=record_id)
        except Exception:
            pass
    return not bool(await _tiktok_abnormal_page_reason(page))


async def _tiktok_video_signature(page: Any) -> str:
    try:
        return str(
            await page.evaluate(
                """() => {
                    const visibleVideos = Array.from(document.querySelectorAll('video'))
                        .map((video) => ({ video, rect: video.getBoundingClientRect() }))
                        .filter(({ rect }) => rect.width > 80 && rect.height > 120 && rect.bottom > 0 && rect.right > 0)
                        .sort((a, b) => (b.rect.width * b.rect.height) - (a.rect.width * a.rect.height));
                    const video = visibleVideos[0]?.video || document.querySelector('video');
                    const canonical = document.querySelector('link[rel="canonical"]')?.href || '';
                    let videoUrl = location.href.split('#')[0];
                    if (!/\/video\/\d+/.test(videoUrl) && video) {
                        let node = video.parentElement;
                        for (let depth = 0; node && depth < 10; depth += 1, node = node.parentElement) {
                            const link = node.matches?.('a[href*="/video/"]') ? node : node.querySelector?.('a[href*="/video/"]');
                            if (link?.href) {
                                videoUrl = link.href;
                                break;
                            }
                        }
                    }
                    const idMatch = `${videoUrl}|${canonical}`.match(/\/video\/(\d+)/);
                    if (idMatch) return `video:${idMatch[1]}`;
                    return [videoUrl, canonical, video?.currentSrc || video?.src || '', video?.poster || '', document.title || ''].join('|');
                }"""
            )
            or ""
        )
    except Exception:
        return str(getattr(page, "url", "") or "")


async def _tiktok_video_playback_info(page: Any) -> Dict[str, Any]:
    try:
        info = await page.evaluate(
            """() => {
                const videos = Array.from(document.querySelectorAll('video'))
                    .map((video) => ({ video, rect: video.getBoundingClientRect() }))
                    .filter(({ rect }) => rect.width > 80 && rect.height > 120 && rect.bottom > 0 && rect.right > 0)
                    .sort((a, b) => (b.rect.width * b.rect.height) - (a.rect.width * a.rect.height));
                const video = videos[0]?.video;
                if (!video) return {};
                const finite = (value) => Number.isFinite(value) && value >= 0 ? Math.round(value * 10) / 10 : 0;
                return {
                    current_time: finite(video.currentTime),
                    duration: finite(video.duration),
                    paused: Boolean(video.paused),
                    ended: Boolean(video.ended),
                    src: video.currentSrc || video.src || ''
                };
            }"""
        )
        return info if isinstance(info, dict) else {}
    except Exception:
        return {}


async def _tiktok_web_playback_restriction_reason(page: Any) -> str:
    try:
        reason = await page.evaluate(
            """() => {
                const markers = [
                    '在 tiktok 应用中观看',
                    '在tiktok应用中观看',
                    '请在 tiktok 应用中观看',
                    '无法在网页端观看',
                    '此视频暂时无法观看',
                    '视频当前不可用',
                    'watch in the tiktok app',
                    'open tiktok to watch',
                    'this video is unavailable',
                    'video currently unavailable'
                ];
                const visible = (element) => {
                    const style = window.getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        Number(style.opacity || 1) > 0 && rect.width > 20 && rect.height > 10 &&
                        rect.bottom > 0 && rect.right > 0;
                };
                for (const element of Array.from(document.querySelectorAll('div, span, p'))) {
                    if (!visible(element)) continue;
                    const text = String(element.innerText || element.textContent || '').replace(/\s+/g, ' ').trim();
                    if (!text || text.length > 180) continue;
                    const lower = text.toLowerCase();
                    if (markers.some((marker) => lower.includes(marker))) return text;
                }
                return '';
            }"""
        )
        return str(reason or "").strip()
    except Exception:
        return ""


async def _is_tiktok_video_page(page: Any) -> bool:
    try:
        url = str(getattr(page, "url", "") or "")
        if "/video/" in url:
            return True
        return bool(
            await page.evaluate(
                """() => {
                    const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                    const height = window.innerHeight || document.documentElement.clientHeight || 720;
                    return Array.from(document.querySelectorAll('video')).some((video) => {
                    const rect = video.getBoundingClientRect();
                    return rect.width > width * 0.28 && rect.height > height * 0.45 &&
                        rect.bottom > 0 && rect.right > 0;
                    });
                }"""
            )
        )
    except Exception:
        return False


async def _collect_tiktok_search_video_candidates(page: Any) -> List[Dict[str, Any]]:
    try:
        candidates = await page.evaluate(
            """() => {
                const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 1280;
                const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 720;
                const anchors = Array.from(document.querySelectorAll('a[href*="/video/"]'));
                const bestByUrl = new Map();
                anchors.forEach((anchor, index) => {
                    const rect = anchor.getBoundingClientRect();
                    const style = window.getComputedStyle(anchor);
                    if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity || 1) <= 0) {
                        return;
                    }
                    if (rect.width < 40 || rect.height < 40) return;
                    try {
                        const url = new URL(anchor.href, location.origin).toString();
                        const area = rect.width * rect.height;
                        const existing = bestByUrl.get(url);
                        if (!existing || area > existing.area) {
                            bestByUrl.set(url, {
                                index,
                                url,
                                area,
                                top: rect.top,
                                left: rect.left,
                                in_viewport: rect.bottom > 0 && rect.right > 0 &&
                                    rect.top < viewportHeight && rect.left < viewportWidth
                            });
                        }
                    } catch (_) {}
                });
                return Array.from(bestByUrl.values()).sort((a, b) =>
                    Number(b.in_viewport) - Number(a.in_viewport) || a.top - b.top || a.left - b.left
                );
            }"""
        )
        return [item for item in candidates if isinstance(item, dict) and item.get("url")]
    except Exception:
        return []


async def _open_tiktok_video_from_search(page: Any, offset: int = 0, record_id: str = "") -> bool:
    if "/search" not in str(getattr(page, "url", "") or "") and await _is_tiktok_video_page(page):
        return True

    for attempt in range(3):
        candidates = await _collect_tiktok_search_video_candidates(page)
        if candidates:
            target_meta = candidates[min(max(offset, 0), len(candidates) - 1)]
            target_index = _safe_int(target_meta.get("index"), -1)
            try:
                if target_index < 0:
                    raise RuntimeError("TikTok搜索结果缺少可点击的视频索引")
                target = page.locator('a[href*="/video/"]').nth(target_index)
                await target.scroll_into_view_if_needed(timeout=5000)
                await _human_delay(page, 500, 1400)
                box = await target.bounding_box()
                if not box or box.get("width", 0) < 20 or box.get("height", 0) < 20:
                    raise RuntimeError("TikTok搜索结果视频卡片不可见")
                click_x = float(box["x"]) + float(box["width"]) * random.uniform(0.35, 0.65)
                click_y = float(box["y"]) + float(box["height"]) * random.uniform(0.30, 0.62)
                await page.mouse.move(click_x, click_y, steps=random.randint(4, 10))
                await _human_delay(page, 180, 650)
                await page.mouse.click(click_x, click_y)
                _update_record_fields(
                    record_id,
                    content_note=f"已点击TikTok搜索结果第 {min(max(offset, 0), len(candidates) - 1) + 1} 个视频，正在进入详情页",
                )
                for _ in range(20):
                    await page.wait_for_timeout(500)
                    if "/search" not in str(getattr(page, "url", "") or "") and await _is_tiktok_video_page(page):
                        await _human_delay(page, 1200, 2600)
                        return True
            except Exception as exc:
                logger.warning(
                    f"[AccountWarmup] tiktok search result click failed record={record_id} "
                    f"attempt={attempt + 1}: {exc}"
                )
        if attempt < 2:
            await _nudge_search_results(page)
            await _human_delay(page, 900, 2200)
    return "/search" not in str(getattr(page, "url", "") or "") and await _is_tiktok_video_page(page)


def _record_tiktok_view_signature(
    record_id: str,
    counts: Dict[str, int],
    seen_signatures: set[str],
    signature: str,
    *,
    content_note: str,
    playback: Optional[Dict[str, Any]] = None,
) -> bool:
    if not signature or signature in seen_signatures:
        return False
    seen_signatures.add(signature)
    counts["view"] = counts.get("view", 0) + 1
    _update_record_fields(record_id, action_counts=counts, content_note=content_note)
    playback = playback or {}
    logger.info(
        f"[AccountWarmup] tiktok view counted record={record_id} "
        f"view={counts.get('view', 0)} duration={playback.get('duration', 0)} "
        f"current={playback.get('current_time', 0)} signature={signature[:80]}"
    )
    return True


async def _watch_tiktok_with_view_tracking(
    page: Any,
    *,
    seconds: int,
    record_id: str,
    counts: Dict[str, int],
    seen_signatures: set[str],
    qualified_watch_seconds: int,
    keyword: str,
    blocked_keyword: str = "",
) -> int:
    restriction_reason = await _tiktok_web_playback_restriction_reason(page)
    if restriction_reason:
        _update_record_fields(
            record_id,
            content_note=f"当前TikTok视频限制网页端观看，已直接跳过：{restriction_reason}",
        )
        logger.info(
            f"[AccountWarmup] tiktok restricted web video skipped record={record_id} "
            f"reason={restriction_reason[:120]}"
        )
        return -1

    current_signature = await _tiktok_video_signature(page)
    current_playback = await _tiktok_video_playback_info(page)
    current_watched = 0
    counted_views = 0
    stalled_samples = 0

    async def finish_segment(signature: str, watched: int, playback: Dict[str, Any]) -> None:
        nonlocal counted_views
        if not signature:
            return
        if watched < qualified_watch_seconds:
            _update_record_fields(
                record_id,
                content_note=f"当前TikTok视频仅停留 {watched} 秒，低于有效门槛 {qualified_watch_seconds} 秒，未计入浏览",
            )
            return
        duration = playback.get("duration", 0)
        prefix = f"命中黑名单「{blocked_keyword}」，" if blocked_keyword else f"关键词「{keyword}」，"
        if _record_tiktok_view_signature(
            record_id,
            counts,
            seen_signatures,
            signature,
            content_note=(
                f"{prefix}已观看 {watched} 秒"
                f"{f'，视频时长约 {duration} 秒' if duration else ''}，"
                f"计入第 {counts.get('view', 0) + 1} 个TikTok浏览"
            ),
            playback=playback,
        ):
            counted_views += 1

    for elapsed in range(max(0, seconds)):
        restriction_reason = await _tiktok_web_playback_restriction_reason(page)
        if restriction_reason:
            _update_record_fields(
                record_id,
                content_note=f"当前TikTok视频限制网页端观看，已直接跳过：{restriction_reason}",
            )
            return -1
        await page.wait_for_timeout(1000)
        sampled_playback = await _tiktok_video_playback_info(page)
        previous_time = float(current_playback.get("current_time") or 0)
        sampled_time = float(sampled_playback.get("current_time") or 0)
        if sampled_time > previous_time + 0.05:
            current_watched += 1
            stalled_samples = 0
        elif (
            sampled_time <= 0
            and float(sampled_playback.get("duration") or 0) <= 0
            and bool(sampled_playback.get("paused", True))
        ):
            stalled_samples += 1
        else:
            stalled_samples = 0
        if stalled_samples >= 4:
            _update_record_fields(
                record_id,
                content_note="当前TikTok视频连续4秒没有可播放媒体或播放进度，已直接跳过",
            )
            logger.info(
                f"[AccountWarmup] tiktok stalled web video skipped record={record_id} "
                f"signature={current_signature[:80]}"
            )
            return -1
        if sampled_playback:
            current_playback = sampled_playback
        if elapsed == max(0, seconds) // 2:
            try:
                size = page.viewport_size or {"width": 1280, "height": 720}
                await page.mouse.move(
                    random.randint(int(size["width"] * 0.25), int(size["width"] * 0.75)),
                    random.randint(int(size["height"] * 0.20), int(size["height"] * 0.75)),
                    steps=random.randint(4, 10),
                )
            except Exception:
                pass
        next_signature = await _tiktok_video_signature(page)
        if next_signature and current_signature and next_signature != current_signature:
            await finish_segment(current_signature, current_watched, current_playback)
            current_signature = next_signature
            current_playback = await _tiktok_video_playback_info(page)
            current_watched = 0
        elif next_signature and not current_signature:
            current_signature = next_signature
            current_playback = await _tiktok_video_playback_info(page)
            current_watched = 0

    latest_playback = await _tiktok_video_playback_info(page)
    await finish_segment(current_signature, current_watched, latest_playback or current_playback)
    return counted_views


async def _advance_tiktok_video(page: Any) -> bool:
    before = await _tiktok_video_signature(page)

    async def changed() -> bool:
        await _human_delay(page, 1200, 2600)
        after = await _tiktok_video_signature(page)
        return bool(after and after != before and await _is_tiktok_video_page(page))

    for selector in (
        '[data-e2e="feed-navigation-next"]',
        '[data-e2e="arrow-right"]',
        '[data-e2e="next-video"]',
        'button[aria-label*="next" i]',
    ):
        try:
            target = page.locator(selector).first
            if await target.count() and await target.is_visible():
                await target.click(timeout=2500)
                if await changed():
                    return True
        except Exception:
            continue
    for key in ("ArrowDown", "PageDown"):
        try:
            await page.keyboard.press(key)
            if await changed():
                return True
        except Exception:
            continue
    try:
        await page.mouse.wheel(0, random.randint(850, 1450))
        return await changed()
    except Exception:
        return False


async def _tiktok_action_state(page: Any, action: str) -> Dict[str, Any]:
    selector_map = {
        "like": '[data-e2e="browse-like-icon"], [data-e2e="like-icon"]',
        "favorite": '[data-e2e="browse-favorite-icon"], [data-e2e="favorite-icon"]',
        "comment": '[data-e2e="browse-comment-icon"], [data-e2e="comment-icon"]',
        "follow": '[data-e2e="browse-follow"] button, [data-e2e="browse-follow"], [data-e2e="feed-follow"]',
    }
    selector = selector_map.get(action)
    if not selector:
        return {"found": False, "active": False}
    try:
        state = await page.evaluate(
            """([selector, action]) => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const visibleArea = (rect) => {
                    const visibleWidth = Math.max(0, Math.min(rect.right, width) - Math.max(rect.left, 0));
                    const visibleHeight = Math.max(0, Math.min(rect.bottom, height) - Math.max(rect.top, 0));
                    return visibleWidth * visibleHeight;
                };
                const visible = (element) => {
                    const style = window.getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        Number(style.opacity || 1) > 0 && visibleArea(rect) > 20;
                };
                const actionStackVisible = Array.from(document.querySelectorAll(
                    '[data-e2e="browse-like-icon"], [data-e2e="like-icon"]'
                )).some(visible);
                const seen = new Set();
                const candidates = Array.from(document.querySelectorAll(selector))
                    .map((raw) => raw.closest('button, [role="button"], a') || raw)
                    .filter((element) => {
                        if (seen.has(element)) return false;
                        seen.add(element);
                        return visible(element);
                    })
                    .map((element) => ({ element, rect: element.getBoundingClientRect() }))
                    .sort((a, b) => visibleArea(b.rect) - visibleArea(a.rect) || a.rect.top - b.rect.top);
                const target = candidates[0]?.element;
                if (!target) {
                    return {
                        found: false,
                        active: action === 'follow' && actionStackVisible,
                        action_stack_visible: actionStackVisible
                    };
                }
                const rect = target.getBoundingClientRect();
                const aria = (target.getAttribute('aria-label') || '').toLowerCase();
                const pressed = (target.getAttribute('aria-pressed') || '').toLowerCase();
                const buttonText = (target.innerText || target.textContent || '').replace(/\s+/g, ' ').trim().toLowerCase();
                const svg = target.querySelector('svg');
                const fragments = [];
                for (const element of [target, svg, ...(svg ? Array.from(svg.querySelectorAll('path, use')) : [])]) {
                    if (!element) continue;
                    const style = window.getComputedStyle(element);
                    fragments.push([
                        style.color || '',
                        style.fill || '',
                        element.getAttribute?.('color') || '',
                        element.getAttribute?.('fill') || '',
                        element.getAttribute?.('class') || ''
                    ].join(' '));
                }
                const colorText = fragments.join(' ');
                let active = false;
                if (action === 'like') {
                    active = pressed === 'true' || /unlike|取消点赞/.test(aria) ||
                        /254,\s*44,\s*85|255,\s*44,\s*85|#fe2c55|#ff2c55/i.test(colorText);
                } else if (action === 'favorite') {
                    active = pressed === 'true' || /remove from favorites|unfavorite|取消收藏|移出收藏|从收藏中移除/.test(aria) ||
                        /255,\s*196|250,\s*206|#ffc400|#face15|#ffd000/i.test(colorText);
                } else if (action === 'follow') {
                    active = pressed === 'true' || /following|unfollow|已关注|取消关注/.test(`${aria} ${buttonText}`);
                }
                return {
                    found: true,
                    active,
                    action_stack_visible: actionStackVisible,
                    aria,
                    pressed,
                    text: buttonText,
                    x: rect.left + rect.width / 2,
                    y: rect.top + Math.min(rect.height / 2, 28)
                };
            }""",
            [selector, action],
        )
        return state if isinstance(state, dict) else {"found": False, "active": False}
    except Exception:
        return {"found": False, "active": False}


async def _click_tiktok_action(page: Any, action: str) -> bool:
    before = await _tiktok_action_state(page, action)
    if action in {"like", "favorite", "follow"} and before.get("active"):
        return False
    if not before.get("found") or before.get("x") is None or before.get("y") is None:
        return False
    try:
        await page.mouse.move(float(before["x"]), float(before["y"]), steps=random.randint(3, 8))
        await _human_delay(page, 150, 550)
        await page.mouse.click(float(before["x"]), float(before["y"]))
        await _human_delay(page, 900, 2200)
        if action == "comment":
            return True
        after = await _tiktok_action_state(page, action)
        return bool(after.get("active"))
    except Exception:
        return False


async def _tiktok_comment_panel_open(page: Any) -> bool:
    try:
        return bool(
            await page.evaluate(
                """() => {
                    const visible = (element) => {
                        const style = window.getComputedStyle(element);
                        const rect = element.getBoundingClientRect();
                        return style.display !== 'none' && style.visibility !== 'hidden' &&
                            Number(style.opacity || 1) > 0 && rect.width > 20 && rect.height > 12 &&
                            rect.bottom > 0 && rect.right > 0;
                    };
                    const selectors = [
                        '[data-e2e="comment-input"]',
                        '[data-e2e="comment-list"]',
                        '[contenteditable="true"][role="textbox"]',
                        'textarea[placeholder*="comment" i]',
                        'input[placeholder*="comment" i]',
                        'textarea[placeholder*="评论"]',
                        'input[placeholder*="评论"]'
                    ];
                    return selectors.some((selector) =>
                        Array.from(document.querySelectorAll(selector)).some(visible)
                    );
                }"""
            )
        )
    except Exception:
        return False


async def _open_tiktok_comment_panel(page: Any) -> bool:
    if await _tiktok_comment_panel_open(page):
        return True
    if not await _click_tiktok_action(page, "comment"):
        return False
    for _ in range(10):
        await page.wait_for_timeout(700)
        if await _tiktok_comment_panel_open(page):
            return True
    return False


async def _close_tiktok_comment_panel(page: Any) -> None:
    if not await _tiktok_comment_panel_open(page):
        return
    for selector in (
        '[data-e2e="browse-close"]',
        '[data-e2e="comment-close"]',
        'button[aria-label*="close" i]',
        'button[aria-label*="关闭"]',
    ):
        try:
            target = page.locator(selector).first
            if await target.count() and await target.is_visible():
                await target.click(timeout=2000)
                await _human_delay(page, 600, 1400)
                if not await _tiktok_comment_panel_open(page):
                    return
        except Exception:
            continue
    try:
        await page.keyboard.press("Escape")
        await _human_delay(page, 600, 1400)
    except Exception:
        pass


async def _browse_tiktok_comments(page: Any) -> bool:
    if not await _open_tiktok_comment_panel(page):
        return False
    try:
        point = await page.evaluate(
            """() => {
                const width = window.innerWidth || document.documentElement.clientWidth || 1280;
                const height = window.innerHeight || document.documentElement.clientHeight || 720;
                const candidates = Array.from(document.querySelectorAll('div, aside, section'))
                    .map((element) => ({ element, rect: element.getBoundingClientRect() }))
                    .filter(({ element, rect }) => rect.width > 260 && rect.height > height * 0.35 &&
                        rect.right > width * 0.55 && element.scrollHeight > element.clientHeight + 40)
                    .sort((a, b) => (b.element.scrollHeight - b.element.clientHeight) -
                        (a.element.scrollHeight - a.element.clientHeight));
                const target = candidates[0];
                if (!target) return { x: width * 0.80, y: height * 0.60 };
                return {
                    x: target.rect.left + target.rect.width * 0.55,
                    y: target.rect.top + target.rect.height * 0.55
                };
            }"""
        )
        x = float((point or {}).get("x") or 900)
        y = float((point or {}).get("y") or 480)
        for _ in range(random.randint(1, 3)):
            await page.mouse.move(x, y, steps=random.randint(3, 8))
            await page.mouse.wheel(0, random.randint(260, 720))
            await _human_delay(page, 800, 1800)
        return True
    except Exception:
        return False


async def _tiktok_comment_occurrences(page: Any, text: str) -> int:
    try:
        return int(
            await page.evaluate(
                """(expected) => {
                    const normalize = (value) => String(value || '').replace(/\s+/g, ' ').trim();
                    const visible = (element) => {
                        const style = window.getComputedStyle(element);
                        const rect = element.getBoundingClientRect();
                        return style.display !== 'none' && style.visibility !== 'hidden' &&
                            Number(style.opacity || 1) > 0 && rect.width > 4 && rect.height > 4 &&
                            rect.bottom > 0 && rect.right > 0;
                    };
                    return Array.from(document.querySelectorAll('p, span, div, li'))
                        .filter((element) => !element.isContentEditable && visible(element))
                        .filter((element) => normalize(element.textContent) === normalize(expected))
                        .length;
                }""",
                text,
            )
        )
    except Exception:
        return 0


async def _send_tiktok_comment(page: Any, text: str) -> bool:
    if not text or not await _open_tiktok_comment_panel(page):
        return False
    before_occurrences = await _tiktok_comment_occurrences(page, text)
    editor = None
    for selector in (
        '[data-e2e="comment-input"] [contenteditable="true"]',
        '[contenteditable="true"][role="textbox"]',
        'textarea[placeholder*="comment" i]',
        'input[placeholder*="comment" i]',
        'textarea[placeholder*="评论"]',
        'input[placeholder*="评论"]',
    ):
        try:
            locator = page.locator(selector)
            for index in range(min(await locator.count(), 6)):
                candidate = locator.nth(index)
                if await candidate.is_visible():
                    editor = candidate
                    break
            if editor:
                break
        except Exception:
            continue
    if not editor:
        return False
    try:
        await editor.click(timeout=2500)
        await editor.fill(text, timeout=3500)
    except Exception:
        try:
            await editor.click(timeout=2500)
            await page.keyboard.press("Control+A")
            await page.keyboard.type(text, delay=_typing_delay())
        except Exception:
            return False
    await _human_delay(page, 500, 1400)

    sent = False
    for selector in (
        '[data-e2e="comment-post"]',
        'button:has-text("Post")',
        '[role="button"]:has-text("Post")',
        'button:has-text("发布")',
        '[role="button"]:has-text("发布")',
        'button:has-text("发送")',
        '[role="button"]:has-text("发送")',
    ):
        try:
            target = page.locator(selector).first
            if await target.count() and await target.is_visible() and await target.is_enabled():
                await target.click(timeout=2500)
                sent = True
                break
        except Exception:
            continue
    if not sent:
        try:
            await editor.press("Enter", timeout=2500)
            sent = True
        except Exception:
            return False
    if not sent:
        return False

    await _human_delay(page, 1500, 3200)
    if await _detect_tiktok_verification(page):
        return False
    for _ in range(8):
        if await _tiktok_comment_occurrences(page, text) > before_occurrences:
            return True
        await page.wait_for_timeout(750)
    return False


async def _assist_tiktok_actions(
    page: Any,
    rules: Dict[str, Any],
    counts: Dict[str, int],
    record_id: str = "",
) -> None:
    active_stage = str(rules.get("active_stage") or "1_3")
    stage_rule = _stage_rule_for_platform(rules, "tiktok", active_stage)
    suggestions = stage_rule.get("suggestions") or rules.get("suggestions") or {}
    probabilities = stage_rule.get("probabilities") or rules.get("probabilities") or {}

    if suggestions.get("like") and _should_act(probabilities.get("like")):
        if await _click_tiktok_action(page, "like"):
            counts["like"] = counts.get("like", 0) + 1
            _persist_action_counts(record_id, counts)

    if suggestions.get("favorite") and _should_act(probabilities.get("favorite")):
        if await _click_tiktok_action(page, "favorite"):
            counts["favorite"] = counts.get("favorite", 0) + 1
            _persist_action_counts(record_id, counts)

    if suggestions.get("follow") and _should_act(probabilities.get("follow")):
        if await _click_tiktok_action(page, "follow"):
            counts["follow"] = counts.get("follow", 0) + 1
            _persist_action_counts(record_id, counts)

    comment_text = _choose_comment(rules)
    commented = False
    if comment_text and suggestions.get("comment") and _should_act(probabilities.get("comment")):
        if await _send_tiktok_comment(page, comment_text):
            counts["comment"] = counts.get("comment", 0) + 1
            _persist_action_counts(record_id, counts)
            commented = True

    if not commented and suggestions.get("browse_comment") and _should_act(probabilities.get("browse_comment")):
        await _browse_tiktok_comments(page)


async def _execute_instagram_warmup(
    *, page, record_id, rules, keyword_list, keyword, deadline, counts, min_watch, max_watch,
    min_switch_swipes, max_switch_swipes, timing, user_id,
):
    from collections import deque
    from platforms.instagram import warmup

    stage_rule = _stage_rule_for_platform(rules, "instagram", str(rules.get("active_stage") or "1_3"))
    suggestions = stage_rule.get("suggestions") or {}
    probabilities = stage_rule.get("probabilities") or {}
    boosts = stage_rule.get("boosts") or {}
    blocked_words = _copy_library_blocked_keywords(rules)
    qualified = max(1, _safe_int(timing.get("qualified_watch_seconds"), 5))
    keywords = list(dict.fromkeys(filter(None, map(warmup.hashtag_query, keyword_list or [keyword]))))
    query = warmup.hashtag_query(keyword)
    keyword_index = keywords.index(query) if query in keywords else 0
    using_feed = not keywords
    seen = set()
    opened_cards = set()
    empty_collections = 0

    def stopped():
        return _record_status(record_id) == "cancelled"

    def should_act(action):
        chance = _safe_float(probabilities.get(action), 0) * _safe_float(boosts.get(action), 1)
        return not stopped() and time.monotonic() < deadline and suggestions.get(action) and _should_act(chance)

    while time.monotonic() < deadline and not stopped():
        collection_url = ""
        video_cards = deque()
        if using_feed:
            _update_record_fields(record_id, content_note="正在浏览 Instagram 推荐 Reels")
            await warmup.navigate(page, "https://www.instagram.com/reels/")
        else:
            query = keywords[keyword_index]
            keyword_index = (keyword_index + 1) % len(keywords)
            _update_record_fields(record_id, content_note=f"正在打开 Instagram 第一个话题合集：{query}")
            try:
                collection_url = await asyncio.wait_for(
                    warmup.open_hashtag_collection(page, query, user_id),
                    timeout=min(28, max(1, deadline - time.monotonic())),
                )
                if collection_url:
                    links = await asyncio.wait_for(
                        warmup.collection_video_links(page), timeout=max(1, deadline - time.monotonic()),
                    )
                    video_cards.extend((code, href) for code, href in links.items() if code not in opened_cards)
            except (asyncio.TimeoutError, warmup.PlaywrightTimeout):
                await warmup.check_session(page, user_id)
            if not video_cards:
                empty_collections += 1
                if empty_collections >= len(keywords):
                    if not opened_cards:
                        raise RuntimeError(f"Instagram 未能打开 {query} 的话题合集或合集内没有可打开的视频")
                    break
                continue
            empty_collections = 0

        for _ in range(random.randint(min_switch_swipes, max_switch_swipes)):
            if stopped() or time.monotonic() >= deadline:
                return
            await warmup.check_session(page, user_id)
            await warmup.dismiss_notifications(page)
            try:
                if using_feed:
                    await page.locator("video, article img").filter(visible=True).first.wait_for(timeout=12000)
                elif video_cards:
                    await warmup.return_to_collection(page, collection_url)
                    code, href = video_cards.popleft()
                    opened_cards.add(code)
                    await warmup.open_collection_video(page, href)
                else:
                    break
            except warmup.PlaywrightTimeout:
                await warmup.check_session(page, user_id)
                if not using_feed:
                    continue
            signature, _, scope = await warmup.visible_media(page, in_collection=not using_feed)
            if not signature:
                if using_feed:
                    raise RuntimeError("Instagram 推荐页未出现可播放的 Reels")
                continue
            if signature not in seen:
                seen.add(signature)
                seconds = _next_watch_seconds(min_watch, max_watch, deadline)
                topic_note = f"话题 {query} 的视频" if not using_feed else "推荐 Reels"
                _update_record_fields(record_id, content_note=f"正在浏览 Instagram {topic_note}，计划停留 {seconds} 秒")
                watched = await warmup.watch_media(page, signature, seconds, stopped, in_collection=not using_feed)
                if watched >= qualified:
                    counts["view"] = counts.get("view", 0) + 1
                    _persist_action_counts(record_id, counts)
                    await warmup.check_session(page, user_id)
                    current, _, scope = await warmup.visible_media(page, in_collection=not using_feed)
                    if current == signature and scope is not None:
                        text = (await scope.inner_text(timeout=2000)).casefold() if blocked_words else ""
                        if not any(word.casefold() in text for word in blocked_words):
                            for action in ("like", "favorite", "follow"):
                                if (should_act(action)
                                        and (await warmup.visible_media(page, in_collection=not using_feed))[0] == signature
                                        and await warmup.toggle_action(scope, action, in_collection=not using_feed)):
                                    counts[action] = counts.get(action, 0) + 1
                                    _persist_action_counts(record_id, counts)
                            comment = _choose_comment(rules)
                            if comment and should_act("comment") and await warmup.comment_on_media(
                                page, scope, comment, signature, in_collection=not using_feed,
                            ):
                                counts["comment"] = counts.get("comment", 0) + 1
                                _persist_action_counts(record_id, counts)
                            elif (should_act("browse_comment")
                                    and (await warmup.visible_media(page, in_collection=not using_feed))[0] == signature
                                    and await warmup.browse_comments(scope, page if using_feed else None)):
                                counts["browse_comment"] = counts.get("browse_comment", 0) + 1
                                _persist_action_counts(record_id, counts)
                            await warmup.check_session(page, user_id)
            if using_feed and not await warmup.advance_reel(page, signature):
                break
    if not counts.get("view") and not stopped():
        raise RuntimeError("Instagram 本次没有达到有效观看时长")


async def _execute_tiktok_warmup(
    *,
    page: Any,
    record_id: str,
    rules: Dict[str, Any],
    keyword_list: List[str],
    keyword: str,
    deadline: float,
    counts: Dict[str, int],
    min_watch: int,
    max_watch: int,
    min_switch_swipes: int,
    max_switch_swipes: int,
    timing: Dict[str, Any],
) -> None:
    keyword_index = max(0, keyword_list.index(keyword)) if keyword in keyword_list else 0
    videos_in_keyword = 0
    switch_after = random.randint(min_switch_swipes, max_switch_swipes)
    seen_video_signatures: set[str] = set()
    qualified_watch_seconds = max(1, _safe_int(timing.get("qualified_watch_seconds"), 5))

    _update_record_fields(record_id, content_note=f"已进入TikTok，正在搜索：{keyword}")
    if not await _search_tiktok_keyword(page, keyword, record_id=record_id):
        raise RuntimeError("未能打开TikTok搜索页，请检查网络、代理或地区可用性")
    if not await _confirm_tiktok_login_ready(page, keyword, record_id=record_id):
        raise RuntimeError("TikTok主站未登录，请重新添加账号并确认主站登录状态")

    opened_first = await _open_tiktok_video_from_search(page, 0, record_id=record_id)
    if not opened_first:
        _update_record_fields(record_id, content_note="TikTok搜索页暂未打开视频，正在切换到推荐页重试")
        await _goto_with_retry(
            page,
            PLATFORM_HOME_URLS["tiktok"],
            record_id=record_id,
            wait_until="domcontentloaded",
            timeout=45000,
            attempts=2,
        )
        await _human_delay(page, 3000, 6500)
        opened_first = await _is_tiktok_video_page(page)
    if not opened_first:
        raise RuntimeError("已打开TikTok页面，但未检测到具体视频播放区域")

    while time.monotonic() < deadline:
        if _record_status(record_id) == "cancelled":
            _update_record_fields(record_id, status="cancelled", summary="用户已停止自动辅助执行", finished_at=_now())
            return
        await _check_and_handle_tiktok_verification(page, record_id, deadline)
        abnormal_reason = await _tiktok_abnormal_page_reason(page)
        if abnormal_reason:
            raise RuntimeError(abnormal_reason)
        if not await _is_tiktok_video_page(page):
            _update_record_fields(record_id, content_note="TikTok视频详情已关闭，正在从搜索结果重新进入下一条视频")
            current_url = str(getattr(page, "url", "") or "")
            if "/search" not in current_url:
                await _search_tiktok_keyword(page, keyword, record_id=record_id)
            reopened = await _open_tiktok_video_from_search(page, videos_in_keyword, record_id=record_id)
            if not reopened:
                raise RuntimeError("当前TikTok页面未检测到视频播放区域，重新点击搜索结果后仍未恢复")
            continue

        signature = await _tiktok_video_signature(page)
        if signature and signature in seen_video_signatures:
            _update_record_fields(record_id, content_note="当前TikTok视频已计入浏览，正在切换下一个视频")
            await _advance_tiktok_video(page)
            continue

        blocked_keyword = await _page_contains_blocked_keyword(page, rules)
        watch_seconds = _next_watch_seconds(min_watch, max_watch, deadline)
        if watch_seconds <= 0:
            break
        if blocked_keyword:
            note = (
                f"当前TikTok内容命中黑名单关键词「{blocked_keyword}」，"
                f"按配置停留 {watch_seconds} 秒后跳过互动"
            )
        else:
            note = (
                f"正在用关键词「{keyword}」观看第 {counts.get('view', 0) + 1} 个TikTok视频，"
                f"预计停留 {watch_seconds} 秒"
            )
        _update_record_fields(record_id, content_note=note)
        counted_views = await _watch_tiktok_with_view_tracking(
            page,
            seconds=watch_seconds,
            record_id=record_id,
            counts=counts,
            seen_signatures=seen_video_signatures,
            qualified_watch_seconds=qualified_watch_seconds,
            keyword=keyword,
            blocked_keyword=blocked_keyword,
        )
        restricted_video = counted_views < 0
        videos_in_keyword += 1 if restricted_video else max(1, counted_views)
        if not restricted_video:
            await _human_delay(page, 300, 1500)
        if counted_views > 0 and not blocked_keyword:
            await _assist_tiktok_actions(page, rules, counts, record_id=record_id)
            _update_record_fields(record_id, action_counts=counts)
            await _check_and_handle_tiktok_verification(page, record_id, deadline)

        if videos_in_keyword >= switch_after and len(keyword_list) > 1 and time.monotonic() < deadline:
            keyword_index = (keyword_index + 1) % len(keyword_list)
            keyword = keyword_list[keyword_index]
            videos_in_keyword = 0
            switch_after = random.randint(min_switch_swipes, max_switch_swipes)
            _update_record_fields(record_id, content_note=f"达到换词浏览数，正在切换TikTok关键词：{keyword}")
            if await _search_tiktok_keyword(page, keyword, record_id=record_id):
                await _check_and_handle_tiktok_verification(page, record_id, deadline)
                await _open_tiktok_video_from_search(page, 0, record_id=record_id)
            continue

        if not await _advance_tiktok_video(page):
            _update_record_fields(record_id, content_note="TikTok未切换到新视频，正在重新打开搜索结果")
            if await _search_tiktok_keyword(page, keyword, record_id=record_id):
                await _open_tiktok_video_from_search(page, videos_in_keyword, record_id=record_id)


async def _execute_kuaishou_warmup(
    *,
    page: Any,
    record_id: str,
    rules: Dict[str, Any],
    keyword_list: List[str],
    keyword: str,
    deadline: float,
    counts: Dict[str, int],
    min_watch: int,
    max_watch: int,
    min_switch_swipes: int,
    max_switch_swipes: int,
    timing: Dict[str, Any],
) -> None:
    keyword_index = max(0, keyword_list.index(keyword)) if keyword in keyword_list else 0
    videos_in_keyword = 0
    switch_after = random.randint(min_switch_swipes, max_switch_swipes)
    seen_video_signatures: set[str] = set()
    qualified_watch_seconds = max(0, _safe_int(timing.get("qualified_watch_seconds"), 0))

    _update_record_fields(record_id, content_note=f"已进入快手，正在搜索：{keyword}")
    search_done = await _search_kuaishou_keyword(page, keyword, record_id=record_id)
    if not search_done:
        raise RuntimeError("未能打开快手主站，请检查账号登录状态或页面是否正常加载")
    if not await _confirm_kuaishou_login_ready(page, keyword, record_id=record_id):
        raise RuntimeError("快手主站未登录，请重新添加账号并完成主站扫码")
    await _human_delay(page, 1200, 2600)

    opened_first = await _open_kuaishou_video_from_search(page, 0, record_id=record_id)
    if not opened_first:
        _update_record_fields(record_id, content_note="快手搜索页暂未打开视频，正在切换到推荐页重试")
        await _goto_with_retry(
            page,
            PLATFORM_HOME_URLS["kuaishou"],
            record_id=record_id,
            wait_until="domcontentloaded",
            timeout=45000,
            attempts=2,
        )
        await _human_delay(page, 3000, 6500)
        opened_first = await _open_kuaishou_video_from_search(page, 0, record_id=record_id) or await _is_kuaishou_video_page(page)
    if not opened_first:
        raise RuntimeError("已打开快手页面，但未能进入具体视频播放页")

    while time.monotonic() < deadline:
        if _record_status(record_id) == "cancelled":
            _update_record_fields(record_id, status="cancelled", summary="用户已停止自动辅助执行", finished_at=_now())
            return
        abnormal_reason = await _kuaishou_abnormal_page_reason(page)
        if abnormal_reason:
            raise RuntimeError(abnormal_reason)
        if not await _is_kuaishou_video_page(page):
            reopened = await _open_kuaishou_video_from_search(page, videos_in_keyword, record_id=record_id)
            if not reopened:
                await _goto_with_retry(
                    page,
                    PLATFORM_HOME_URLS["kuaishou"],
                    record_id=record_id,
                    wait_until="domcontentloaded",
                    timeout=45000,
                    attempts=2,
                )
                await _human_delay(page, 2600, 5600)
                reopened = await _open_kuaishou_video_from_search(page, 0, record_id=record_id) or await _is_kuaishou_video_page(page)
            if not reopened:
                raise RuntimeError("当前停留在快手列表页，未进入视频播放页，已停止防止假刷")
            abnormal_reason = await _kuaishou_abnormal_page_reason(page)
            if abnormal_reason:
                raise RuntimeError(abnormal_reason)

        blocked_keyword = await _page_contains_blocked_keyword(page, rules)
        if blocked_keyword:
            watch_seconds = _next_watch_seconds(min_watch, max_watch, deadline)
            if watch_seconds <= 0:
                break
            if await _kuaishou_current_video_seen(page, seen_video_signatures):
                _update_record_fields(record_id, content_note="当前快手视频已计入浏览，正在切换下一个视频")
                await _advance_kuaishou_video(page)
                continue
            _update_record_fields(
                record_id,
                content_note=(
                    f"当前快手内容命中黑名单关键词「{blocked_keyword}」，"
                    f"按配置停留 {watch_seconds} 秒后跳过互动并切换下一个视频"
                ),
            )
            counted_views = await _watch_kuaishou_with_view_tracking(
                page,
                seconds=watch_seconds,
                record_id=record_id,
                counts=counts,
                seen_signatures=seen_video_signatures,
                qualified_watch_seconds=qualified_watch_seconds,
                keyword=keyword,
                blocked_keyword=blocked_keyword,
            )
            await _human_delay(page, 300, 1500)
            await _advance_kuaishou_video(page)
            videos_in_keyword += max(1, counted_views)
        else:
            watch_seconds = _next_watch_seconds(min_watch, max_watch, deadline)
            if watch_seconds <= 0:
                break
            if await _kuaishou_current_video_seen(page, seen_video_signatures):
                _update_record_fields(record_id, content_note="当前快手视频已计入浏览，正在切换下一个视频")
                await _advance_kuaishou_video(page)
                continue
            _update_record_fields(
                record_id,
                content_note=f"正在用关键词「{keyword}」辅助观看第 {counts.get('view', 0) + 1} 个快手视频，预计停留 {watch_seconds} 秒",
            )
            counted_views = await _watch_kuaishou_with_view_tracking(
                page,
                seconds=watch_seconds,
                record_id=record_id,
                counts=counts,
                seen_signatures=seen_video_signatures,
                qualified_watch_seconds=qualified_watch_seconds,
                keyword=keyword,
            )
            await _human_delay(page, 300, 1500)
            if counted_views > 0:
                await _assist_kuaishou_actions(page, rules, counts, record_id=record_id)
                _update_record_fields(record_id, action_counts=counts)
            await _check_and_handle_verification(page, record_id, deadline)
            videos_in_keyword += max(1, counted_views)

        if videos_in_keyword >= switch_after and len(keyword_list) > 1 and time.monotonic() < deadline:
            keyword_index = (keyword_index + 1) % len(keyword_list)
            keyword = keyword_list[keyword_index]
            videos_in_keyword = 0
            switch_after = random.randint(min_switch_swipes, max_switch_swipes)
            _update_record_fields(record_id, content_note=f"达到换词滑动数，正在切换快手关键词：{keyword}")
            await _search_kuaishou_keyword(page, keyword, record_id=record_id)
            await _human_delay(page, 1200, 2600)
            opened = await _open_kuaishou_video_from_search(page, 0, record_id=record_id)
            if not opened:
                _update_record_fields(record_id, content_note=f"关键词「{keyword}」暂未打开快手视频，切换到推荐页继续")
                await _goto_with_retry(
                    page,
                    PLATFORM_HOME_URLS["kuaishou"],
                    record_id=record_id,
                    wait_until="domcontentloaded",
                    timeout=45000,
                    attempts=2,
                )
                await _human_delay(page, 2600, 5600)
                await _open_kuaishou_video_from_search(page, 0, record_id=record_id)
            continue

        advanced = await _advance_kuaishou_video(page)
        if not advanced:
            try:
                await page.mouse.wheel(0, random.randint(650, 1300))
            except Exception:
                pass
            await _human_delay(page, 900, 2400)


async def _execute_xiaohongshu_warmup(
    *,
    page: Any,
    record_id: str,
    rules: Dict[str, Any],
    keyword_list: List[str],
    keyword: str,
    deadline: float,
    counts: Dict[str, int],
    min_watch: int,
    max_watch: int,
    min_switch_swipes: int,
    max_switch_swipes: int,
    timing: Dict[str, Any],
) -> None:
    keyword_index = max(0, keyword_list.index(keyword)) if keyword in keyword_list else 0
    browses_in_keyword = 0
    switch_after = random.randint(min_switch_swipes, max_switch_swipes)

    _update_record_fields(record_id, content_note=f"已进入小红书，正在搜索：{keyword}")
    search_done = await _search_xiaohongshu_keyword(page, keyword, record_id=record_id)
    if not search_done:
        raise RuntimeError("未能打开小红书搜索页，请检查账号登录状态或页面是否正常加载")
    if not await _confirm_xiaohongshu_login_ready(page, keyword, record_id=record_id):
        raise RuntimeError("小红书主站未登录，请重新添加账号并完成主站二次扫码")
    await _human_delay(page, 1200, 2600)

    while time.monotonic() < deadline:
        if _record_status(record_id) == "cancelled":
            _update_record_fields(record_id, status="cancelled", summary="用户已停止自动辅助执行", finished_at=_now())
            return

        counts["view"] = counts.get("view", 0) + 1
        remaining_seconds = max(0, int(deadline - time.monotonic()))
        if remaining_seconds <= 0:
            break
        watch_seconds = min(random.randint(min_watch, max_watch), remaining_seconds)
        _update_record_fields(
            record_id,
            action_counts=counts,
            content_note=f"正在用关键词「{keyword}」打开小红书笔记第 {counts.get('view', 0)} 条，预计观看 {watch_seconds} 秒",
        )

        opened_note = await _open_xiaohongshu_note_from_search(page, browses_in_keyword, record_id=record_id)
        if opened_note:
            blocked_keyword = await _page_contains_blocked_keyword(page, rules)
            if blocked_keyword:
                counts["view"] = max(0, counts.get("view", 0) - 1)
                _update_record_fields(
                    record_id,
                    action_counts=counts,
                    content_note=f"小红书笔记命中黑名单关键词「{blocked_keyword}」，已跳过互动",
                )
                await _close_xiaohongshu_note_detail(page)
                browses_in_keyword += 1
                await page.wait_for_timeout(random.randint(800, 1600))
                continue
            _update_record_fields(
                record_id,
                action_counts=counts,
                content_note=f"正在观看小红书笔记详情：关键词「{keyword}」第 {counts.get('view', 0)} 条，预计停留 {watch_seconds} 秒",
            )
            half_wait = max(1, watch_seconds // 2)
            await page.wait_for_timeout(half_wait * 1000)
            try:
                await page.mouse.wheel(0, random.randint(350, 900))
            except Exception:
                pass
            await page.wait_for_timeout(max(1, watch_seconds - half_wait) * 1000)
            await _assist_xiaohongshu_actions(page, rules, counts, record_id=record_id)
            _update_record_fields(record_id, action_counts=counts)
            _update_record_fields(record_id, content_note=f"已观看小红书笔记，正在关闭详情并返回搜索结果页：关键词「{keyword}」")
            closed = await _close_xiaohongshu_note_detail(page)
            if not closed:
                await _search_xiaohongshu_keyword(page, keyword, record_id=record_id)
        else:
            _update_record_fields(
                record_id,
                action_counts=counts,
                content_note=f"未找到可打开的小红书笔记，正在滚动搜索结果：关键词「{keyword}」",
            )
            counts["view"] = max(0, counts.get("view", 0) - 1)
            _update_record_fields(record_id, action_counts=counts)
            await _nudge_search_results(page)
            await page.wait_for_timeout(min(3, watch_seconds) * 1000)

        try:
            await page.mouse.wheel(0, random.randint(650, 1200))
        except Exception:
            pass
        await page.wait_for_timeout(random.randint(800, 1600))
        browses_in_keyword += 1

        if browses_in_keyword >= switch_after and len(keyword_list) > 1 and time.monotonic() < deadline:
            keyword_index = (keyword_index + 1) % len(keyword_list)
            keyword = keyword_list[keyword_index]
            browses_in_keyword = 0
            switch_after = random.randint(min_switch_swipes, max_switch_swipes)
            _update_record_fields(record_id, content_note=f"达到换词滑动数，正在切换小红书关键词：{keyword}")
            await _search_xiaohongshu_keyword(page, keyword, record_id=record_id)
            await _human_delay(page, 1200, 2600)


def _observe_warmup_browser_lifecycle(browser, context, page, record_id: str) -> Dict[str, Any]:
    """Log unexpected closure without treating our own cleanup as a crash."""
    state: Dict[str, Any] = {"closing": False}
    started = time.monotonic()

    def observe(event: str) -> None:
        if not state["closing"]:
            if event in {"page_closed", "context_closed"}:
                state["window_closed"] = True
            elif event == "page_crashed":
                state["page_crashed"] = True
            logger.warning(
                f"[AccountWarmup] unexpected browser event record={record_id} "
                f"event={event} elapsed={time.monotonic() - started:.1f}s"
            )

    browser.on("disconnected", lambda *_: observe("browser_disconnected"))
    context.on("close", lambda *_: observe("context_closed"))
    page.on("close", lambda *_: observe("page_closed"))
    page.on("crash", lambda *_: observe("page_crashed"))
    return state


def _stop_closed_instagram_window(record_id: str, lifecycle: Optional[Dict[str, Any]], counts: Dict[str, int]) -> bool:
    if not lifecycle or not lifecycle.get("window_closed") or lifecycle.get("page_crashed"):
        return False
    if _record_status(record_id) != "cancelled":
        _update_record_fields(
            record_id, status="cancelled", summary="Instagram 浏览器窗口已关闭",
            content_note="浏览器窗口已关闭，养号已停止", action_counts=counts, finished_at=_now(),
        )
    return True


async def _execute_warmup_record(record_id: str) -> None:
    browser = None
    context = None
    page = None
    playwright = None
    browser_lifecycle = None
    platform = ""
    counts: Dict[str, int] = {}
    try:
        store = _load_store()
        record = _find_by_id(store["records"], record_id)
        if not record:
            return
        binding = _find_by_id(store["bindings"], record.get("binding_id", ""))
        persona = _find_by_id(store["personas"], record.get("persona_id", ""))
        if not binding or not persona:
            raise RuntimeError("账号关联或人设不存在")

        account = cookie_manager.get_account_by_id(record.get("account_id", ""))
        if not account:
            account = _repair_binding_account(store, binding)
            if account:
                record["account_id"] = account.get("account_id") or record.get("account_id")
                record["account_name"] = account.get("name") or record.get("account_name") or ""
                record["platform"] = account.get("platform") or record.get("platform") or binding.get("platform")
                record["updated_at"] = _now()
                _save_store(store)
            else:
                raise RuntimeError("账号不存在")
        platform = str(account.get("platform") or binding.get("platform") or record.get("platform") or "douyin").lower()
        if platform not in SUPPORTED_WARMUP_PLATFORMS:
            raise RuntimeError(f"当前自动辅助执行暂不支持{PLATFORM_LABELS.get(platform, platform)}")
        cookie_file = account.get("cookie_file") or account.get("cookieFile")
        if not cookie_file:
            raise RuntimeError("该账号缺少 cookie_file")
        cookie_path = Path(resolve_cookie_file(cookie_file))
        if not cookie_path.exists():
            raise RuntimeError(f"Cookie 文件不存在: {cookie_path}")
        storage_state = json.loads(cookie_path.read_text(encoding="utf-8"))

        rules = _public_persona(persona)["rules"]
        auto_stage, warmup_day = _warmup_stage_for_account(store, str(record.get("account_id") or ""))
        active_stage = str(record.get("active_stage") or auto_stage or "1_3")
        if active_stage not in {"1_3", "4_7"}:
            active_stage = "1_3"
        rules["active_stage"] = active_stage
        stage_rule = _stage_rule_for_platform(rules, platform, active_stage)
        runtime_reason = _runtime_block_reason(rules, platform, active_stage)
        if runtime_reason:
            raise RuntimeError(runtime_reason)
        timing = (stage_rule.get("timing") or rules.get("timing") or {})
        min_watch = _safe_int(timing.get("video_min_seconds"), 8)
        max_watch = max(min_watch, _safe_int(timing.get("video_max_seconds"), 25))
        min_switch_swipes = max(1, _safe_int(timing.get("keyword_switch_min_swipes"), 4))
        max_switch_swipes = max(min_switch_swipes, _safe_int(timing.get("keyword_switch_max_swipes"), 8))
        planned_minutes = max(1, min(_safe_int(record.get("planned_minutes"), 20), 240))
        counts = dict(record.get("action_counts") or {})
        summary = f"{_stage_label(active_stage, warmup_day)}，自动辅助执行已启动：关键词 {record.get('keyword')}"
        await _wait_for_warmup_browser_start_slot(record_id)
        if _record_status(record_id) == "cancelled":
            _update_record_fields(record_id, status="cancelled", summary="用户已停止自动辅助执行", finished_at=_now())
            return
        deadline = time.monotonic() + planned_minutes * 60
        _update_record_fields(
            record_id,
            status="running",
            started_at=_now(),
            active_stage=active_stage,
            warmup_day=warmup_day,
            stage_label=_stage_label(active_stage, warmup_day),
            summary=summary,
            content_note=f"正在打开{PLATFORM_LABELS.get(platform, platform)}养号入口",
        )

        playwright = await async_playwright().start()
        browser, context, fingerprint, network, _ = await _create_warmup_browser_context(
            playwright,
            platform=platform,
            account=account,
            storage_state=storage_state,
            record_id=record_id,
        )
        page = await context.new_page()
        browser_lifecycle = _observe_warmup_browser_lifecycle(browser, context, page, record_id)
        if network.get("mode") == "bound_proxy" or platform == "tiktok":
            if not fingerprint or not fingerprint.get("device_id"):
                raise RuntimeError(f"{PLATFORM_LABELS.get(platform, platform)}账号稳定指纹生成失败，已停止养号")
            outbound_ip = await _verify_warmup_browser_outbound_ip(
                browser,
                network,
                record_id,
                platform=platform,
            )
            network_note = network.get("description") or f"{PLATFORM_LABELS.get(platform, platform)}网络已准备"
            if outbound_ip:
                network_note = f"{network_note}；浏览器公网出口已验证为 {outbound_ip}"
            else:
                network_note = f"{network_note}；公网出口检测暂不可用"
            _update_record_fields(
                record_id,
                network_mode=network.get("mode"),
                proxy_ip_id=network.get("ip_id") or "",
                outbound_ip=outbound_ip,
                fingerprint_status="stable",
                content_note=network_note,
            )

        keyword_list = _copy_library_keywords(rules)
        keyword = record.get("keyword") or (keyword_list[0] if keyword_list else "")
        if keyword and keyword not in keyword_list:
            keyword_list.insert(0, keyword)
        if not keyword_list:
            keyword_list = [keyword]
        keyword_index = max(0, keyword_list.index(keyword)) if keyword in keyword_list else 0
        videos_in_keyword = 0
        switch_after = random.randint(min_switch_swipes, max_switch_swipes)

        if platform == "instagram":
            await _execute_instagram_warmup(
                page=page, record_id=record_id, rules=rules, keyword_list=keyword_list, keyword=keyword,
                deadline=deadline, counts=counts, min_watch=min_watch, max_watch=max_watch,
                min_switch_swipes=min_switch_swipes, max_switch_swipes=max_switch_swipes,
                timing=timing, user_id=str(account["user_id"]),
            )
            if _stop_closed_instagram_window(record_id, browser_lifecycle, counts):
                return
            if _record_status(record_id) != "cancelled":
                if not counts.get("view"):
                    raise RuntimeError("Instagram 本次没有达到有效观看时长")
                _update_record_fields(
                    record_id, status="finished", action_counts=counts, summary="Instagram 养号完成",
                    content_note=f"有效浏览 {counts.get('view', 0)} 条作品", finished_at=_now(),
                )
            return

        if platform == "tiktok":
            _update_record_fields(record_id, content_note="正在打开TikTok主站")
            await _execute_tiktok_warmup(
                page=page,
                record_id=record_id,
                rules=rules,
                keyword_list=keyword_list,
                keyword=keyword,
                deadline=deadline,
                counts=counts,
                min_watch=min_watch,
                max_watch=max_watch,
                min_switch_swipes=min_switch_swipes,
                max_switch_swipes=max_switch_swipes,
                timing=timing,
            )
            _update_record_fields(
                record_id,
                status="finished",
                action_counts=counts,
                summary="自动辅助执行完成",
                content_note=f"完成TikTok浏览 {counts.get('view', 0)} 次",
                finished_at=_now(),
            )
            return

        if platform == "kuaishou":
            _update_record_fields(record_id, content_note="正在打开快手主站")
            await _execute_kuaishou_warmup(
                page=page,
                record_id=record_id,
                rules=rules,
                keyword_list=keyword_list,
                keyword=keyword,
                deadline=deadline,
                counts=counts,
                min_watch=min_watch,
                max_watch=max_watch,
                min_switch_swipes=min_switch_swipes,
                max_switch_swipes=max_switch_swipes,
                timing=timing,
            )
            _update_record_fields(
                record_id,
                status="finished",
                action_counts=counts,
                summary="自动辅助执行完成",
                content_note=f"完成快手浏览 {counts.get('view', 0)} 次",
                finished_at=_now(),
            )
            return

        if platform == "xiaohongshu":
            _update_record_fields(record_id, content_note="正在打开小红书搜索页")
            await _execute_xiaohongshu_warmup(
                page=page,
                record_id=record_id,
                rules=rules,
                keyword_list=keyword_list,
                keyword=keyword,
                deadline=deadline,
                counts=counts,
                min_watch=min_watch,
                max_watch=max_watch,
                min_switch_swipes=min_switch_swipes,
                max_switch_swipes=max_switch_swipes,
                timing=timing,
            )
            _update_record_fields(
                record_id,
                status="finished",
                action_counts=counts,
                summary="自动辅助执行完成",
                content_note=f"完成小红书浏览 {counts.get('view', 0)} 次",
                finished_at=_now(),
            )
            return

        _update_record_fields(record_id, content_note="正在打开创作者中心，并点击右上角抖音入口")
        page = await _enter_douyin_from_creator(context, page, keyword, record_id=record_id)
        _update_record_fields(record_id, content_note=f"已进入抖音，正在搜索：{keyword}")
        search_done = await _search_douyin_keyword(page, keyword, record_id=record_id)
        if not search_done:
            raise RuntimeError("未找到抖音搜索框，请检查页面是否正常加载")
        _update_record_fields(record_id, content_note=f"已搜索关键词「{keyword}」，正在等待视频列表加载")
        if not await _wait_for_douyin_search_videos_loaded(page, timeout_ms=45000):
            await _nudge_search_results(page)
            await _wait_for_douyin_search_videos_loaded(page, timeout_ms=30000)

        opened_first = await _open_douyin_video_with_retries(page, start_offset=0, attempts=5)
        if not opened_first:
            raise RuntimeError("已打开搜索结果页，但未能进入具体视频播放页")

        while time.monotonic() < deadline:
            if _record_status(record_id) == "cancelled":
                _update_record_fields(record_id, status="cancelled", summary="用户已停止自动辅助执行", finished_at=_now())
                return
            if not await _is_douyin_video_page(page):
                reopened = await _open_douyin_video_with_retries(page, start_offset=videos_in_keyword, attempts=4)
                if not reopened:
                    raise RuntimeError("当前停留在搜索结果页，未进入视频播放页，已停止防止假刷")
            blocked_keyword = await _page_contains_blocked_keyword(page, rules)
            if blocked_keyword:
                counts["view"] = counts.get("view", 0) + 1
                watch_seconds = _next_watch_seconds(min_watch, max_watch, deadline)
                if watch_seconds <= 0:
                    break
                _update_record_fields(
                    record_id,
                    action_counts=counts,
                    content_note=(
                        f"当前视频命中黑名单关键词「{blocked_keyword}」，"
                        f"按配置停留 {watch_seconds} 秒后跳过互动并切换下一个视频"
                    ),
                )
                await _watch_with_natural_motion(page, watch_seconds)
                await _human_delay(page, 300, 1500)
                advanced = await _advance_douyin_video(page)
                videos_in_keyword += 1
                if (not advanced or videos_in_keyword >= switch_after) and len(keyword_list) > 1 and time.monotonic() < deadline:
                    keyword_index = (keyword_index + 1) % len(keyword_list)
                    keyword = keyword_list[keyword_index]
                    videos_in_keyword = 0
                    switch_after = random.randint(min_switch_swipes, max_switch_swipes)
                    _update_record_fields(record_id, content_note=f"黑名单视频较多，已切换关键词：{keyword}")
                    await _goto_with_retry(
                        page,
                        f"https://www.douyin.com/search/{quote(keyword)}?type=video",
                        record_id=record_id,
                        wait_until="domcontentloaded",
                        timeout=45000,
                        attempts=2,
                    )
                    await _human_delay(page, 2500, 5200)
                    if not await _wait_for_douyin_search_videos_loaded(page, timeout_ms=45000):
                        await _nudge_search_results(page)
                        await _wait_for_douyin_search_videos_loaded(page, timeout_ms=30000)
                    opened = await _open_douyin_video_with_retries(page, start_offset=0, attempts=5)
                    if not opened:
                        raise RuntimeError(f"关键词「{keyword}」未能打开具体视频页")
                continue

            counts["view"] = counts.get("view", 0) + 1
            watch_seconds = _next_watch_seconds(min_watch, max_watch, deadline)
            if watch_seconds <= 0:
                break
            _update_record_fields(
                record_id,
                action_counts=counts,
                content_note=f"正在用关键词「{keyword}」辅助浏览第 {counts.get('view', 0)} 个视频，预计停留 {watch_seconds} 秒",
            )
            await _watch_with_natural_motion(page, watch_seconds)
            await _human_delay(page, 300, 1500)
            await _assist_actions(
                page,
                rules,
                counts,
                record_id=record_id,
                account_id=str(account.get("account_id") or ""),
            )
            _update_record_fields(record_id, action_counts=counts)
            await _check_and_handle_verification(page, record_id, deadline)
            videos_in_keyword += 1

            if videos_in_keyword >= switch_after and len(keyword_list) > 1 and time.monotonic() < deadline:
                keyword_index = (keyword_index + 1) % len(keyword_list)
                keyword = keyword_list[keyword_index]
                videos_in_keyword = 0
                switch_after = random.randint(min_switch_swipes, max_switch_swipes)
                _update_record_fields(record_id, content_note=f"达到换词滑动数，正在切换关键词：{keyword}")
                await _goto_with_retry(
                    page,
                    f"https://www.douyin.com/search/{quote(keyword)}?type=video",
                    record_id=record_id,
                    wait_until="domcontentloaded",
                    timeout=45000,
                    attempts=2,
                )
                await _human_delay(page, 3000, 6500)
                _update_record_fields(record_id, content_note=f"已切换关键词「{keyword}」，正在等待视频列表加载")
                if not await _wait_for_douyin_search_videos_loaded(page, timeout_ms=45000):
                    await _nudge_search_results(page)
                    await _wait_for_douyin_search_videos_loaded(page, timeout_ms=30000)
                opened = await _open_douyin_video_with_retries(page, start_offset=0, attempts=5)
                if not opened:
                    skipped_keyword = keyword
                    if len(keyword_list) > 1:
                        keyword_index = (keyword_index + 1) % len(keyword_list)
                        keyword = keyword_list[keyword_index]
                        _update_record_fields(record_id, content_note=f"关键词「{skipped_keyword}」暂未打开视频，已跳过并切换到：{keyword}")
                        await _goto_with_retry(
                            page,
                            f"https://www.douyin.com/search/{quote(keyword)}?type=video",
                            record_id=record_id,
                            wait_until="domcontentloaded",
                            timeout=45000,
                            attempts=2,
                        )
                        await _human_delay(page, 3000, 6500)
                        _update_record_fields(record_id, content_note=f"已切换关键词「{keyword}」，正在等待视频列表加载")
                        if not await _wait_for_douyin_search_videos_loaded(page, timeout_ms=45000):
                            await _nudge_search_results(page)
                            await _wait_for_douyin_search_videos_loaded(page, timeout_ms=30000)
                        opened = await _open_douyin_video_with_retries(page, start_offset=0, attempts=5)
                    if not opened:
                        _update_record_fields(record_id, content_note=f"关键词「{skipped_keyword}」暂未打开视频，继续保留任务运行并尝试下一轮")
                        await _human_delay(page, 1000, 2600)
                        continue
                await _human_delay(page, 1000, 2600)
                continue

            try:
                await _human_delay(page, 350, 1400)
                await page.keyboard.press("ArrowDown")
            except Exception:
                try:
                    await page.mouse.wheel(0, random.randint(650, 1300))
                except Exception:
                    pass
            await _human_delay(page, 900, 2400)

        _update_record_fields(
            record_id,
            status="finished",
            action_counts=counts,
            summary="自动辅助执行完成",
            content_note=f"完成浏览 {counts.get('view', 0)} 个视频",
            finished_at=_now(),
        )
    except Exception as exc:
        if platform == "instagram" and _stop_closed_instagram_window(record_id, browser_lifecycle, counts):
            return
        logger.exception(f"[AccountWarmup] auto assist failed record={record_id}: {exc}")
        screenshot_path = await _save_error_screenshot(page, record_id)
        screenshot_note = f"；错误截图：{screenshot_path}" if screenshot_path else "；错误截图保存失败"
        _update_record_fields(
            record_id,
            status="failed",
            summary="自动辅助执行失败",
            action_counts=counts,
            content_note=f"{exc}{screenshot_note}",
            finished_at=_now(),
        )
    finally:
        if browser_lifecycle is not None:
            browser_lifecycle["closing"] = True
        try:
            if context:
                await context.close()
        except Exception:
            pass
        try:
            if browser:
                await browser.close()
        except Exception:
            pass
        try:
            if playwright:
                await playwright.stop()
        except Exception:
            pass


class PersonaPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    positioning: str = Field("", max_length=300)
    description: str = Field("", max_length=1000)
    status: str = "normal"
    sort_order: int = 0
    business_unit: str = ""
    creator: str = ""
    remark: str = ""
    rules: Dict[str, Any] = Field(default_factory=dict)


class PersonaPatch(BaseModel):
    name: Optional[str] = None
    positioning: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    sort_order: Optional[int] = None
    business_unit: Optional[str] = None
    creator: Optional[str] = None
    remark: Optional[str] = None
    rules: Optional[Dict[str, Any]] = None


class BindingPayload(BaseModel):
    account_id: str = Field(..., min_length=1)
    persona_id: str = Field(..., min_length=1)
    note: str = ""


class RecordStartPayload(BaseModel):
    binding_id: str = Field(..., min_length=1)
    keyword: Optional[str] = None
    planned_minutes: Optional[int] = Field(None, ge=1, le=240)
    auto_run: bool = False


class RecordBatchStartPayload(BaseModel):
    binding_ids: List[str] = Field(..., min_items=1)
    keyword: Optional[str] = None
    planned_minutes: Optional[int] = Field(None, ge=1, le=240)
    auto_run: bool = True


class RecordPatchPayload(BaseModel):
    status: Optional[str] = None
    summary: Optional[str] = None
    action_counts: Optional[Dict[str, int]] = None
    content_note: Optional[str] = None


class WarmupQueueConfigPayload(BaseModel):
    max_concurrency: int = Field(..., ge=1, le=20)


def _capacity_note_text(info: Dict[str, Any]) -> str:
    """把额度来源翻译成一句能解释清楚的话。"""
    value = info.get("recommended_concurrent_accounts") or 0
    if not value:
        return ""
    available_gb = (info.get("available_mb") or 0) / 1024
    reserve_gb = (info.get("reserved_mb") or 0) / 1024
    budget = info.get("per_account_mb") or 0
    source = info.get("budget_source") or "default"
    source_label = {
        "measured": "，实测",
        "probe": "，本机测速",
        "probe_safe_floor": "，本机测速但按发布安全下限计",
        "measured_safe_floor": "，实测但按发布安全下限计",
        "env": "，手动指定",
    }.get(source, "")
    if info.get("limited_by") == "hard_cap":
        return (
            f"本机建议并发 {value}（已到并发上限设置 {info.get('hard_cap')}；"
            f"可用内存 {available_gb:.1f}GB，每账号 {budget}MB{source_label}）"
        )
    if info.get("limited_by") == "available_memory" and (info.get("usable_mb") or 0) <= 0:
        return (
            f"本机建议并发 {value}（可用内存 {available_gb:.1f}GB 已被其它程序占满，"
            f"仅够 {value} 个账号，建议先关掉部分软件）"
        )
    return (
        f"本机建议并发 {value}（可用内存 {available_gb:.1f}GB − 产品预留 {reserve_gb:.1f}GB"
        f" = {info.get('usable_mb', 0) / 1024:.1f}GB，每账号 {budget}MB{source_label}）"
    )


def _recommended_concurrency() -> int:
    """本机建议并发（按内存算），供界面提示用户不要把并发填得过高。"""
    try:
        from fastapi_app.core.capacity import recommended_concurrent_accounts

        return recommended_concurrent_accounts()
    except Exception as exc:
        logger.warning(f"[AccountWarmup] recommended concurrency unavailable: {exc}")
        return 0


def _capacity_fields() -> Dict[str, Any]:
    try:
        from fastapi_app.core.capacity import describe

        info = describe()
    except Exception as exc:
        logger.warning(f"[AccountWarmup] capacity describe failed: {exc}")
        return {"recommended_concurrency": 0, "capacity_note": ""}
    return {
        "recommended_concurrency": info.get("recommended_concurrent_accounts") or 0,
        "capacity_note": _capacity_note_text(info),
        "shared_browser": bool(info.get("shared_browser")),
        "per_account_mb": info.get("per_account_mb"),
        "capacity_limited_by": info.get("limited_by"),
        "capacity_detail": info,
    }


class CapacityProbePayload(BaseModel):
    """本机测速参数。"""

    accounts: int = 3
    seconds: int = 45


def _capacity_probe_busy() -> bool:
    """Check local records, Redis leases, publish state, and outreach runs."""
    with _RUNNING_LOCK:
        if _WARMUP_ACTIVE_IDS or _WARMUP_QUEUED_IDS:
            return True
    if concurrency_controller.has_active_leases():
        return True
    try:
        from fastapi_app.tasks.task_state_manager import task_state_manager

        if (task_state_manager.get_queue_stats() or {}).get("running", 0) > 0:
            return True
    except Exception:
        return True
    try:
        from fastapi_app.services.douyin_link_search_service import douyin_link_search_service
        from fastapi_app.services.douyin_search_outreach_service import douyin_search_outreach_service

        for service in (douyin_link_search_service, douyin_search_outreach_service):
            tasks = service.list_tasks(limit=500).get("items", [])
            if any(str(item.get("status")) in {"queued", "running", "waiting_verification"} for item in tasks):
                return True
    except Exception:
        return True
    return False


@router.post("/capacity-probe")
async def capacity_probe(payload: CapacityProbePayload) -> Dict[str, Any]:
    """本机测速：真实开 N 个静默浏览器，测出每账号占用后回写额度。"""
    import asyncio
    import os
    import time as _time

    import psutil

    from fastapi_app.core import capacity as capacity_module
    from myUtils.browser_pool import browser_pool
    from myUtils.playwright_context_factory import create_context_with_policy
    from utils.playwright_provider import async_playwright

    accounts = max(1, min(6, int(payload.accounts or 3)))
    seconds = max(15, min(180, int(payload.seconds or 45)))
    exe = capacity_module._browser_exe()

    # Acquire the distributed probe lock before checking activity. New publish,
    # warmup, and outreach leases are rejected while this lock is held.
    probe_token = concurrency_controller.acquire_capacity_probe_lock(
        ttl_seconds=max(900, seconds + 120)
    )
    if not probe_token:
        raise HTTPException(status_code=409, detail={"message": "当前已有测速任务，请稍后再试"})

    try:
        # 有任务在跑时不做测速：既会抢内存，也会干扰正在进行的养号/发布。
        with _RUNNING_LOCK:
            busy = len(_WARMUP_ACTIVE_IDS)
        if _capacity_probe_busy():
            raise HTTPException(
                status_code=409,
                detail={"message": f"当前有运行中的任务（养号 {busy} 个或其他任务），请全部停止后再测速"},
            )
    except Exception:
        concurrency_controller.release_capacity_probe_lock(probe_token)
        raise
    # 记下测速前的共享浏览器租约数：只有本来就没人用时，测速结束才可以关浏览器
    try:
        refs_before = sum(int(v) for v in browser_pool.stats().get("refs", {}).values())
    except Exception:
        refs_before = 0

    def chrome_rss() -> float:
        total = 0
        for process in psutil.process_iter(["exe", "name", "memory_info"]):
            try:
                name = (process.info.get("name") or "").lower()
                path = (process.info.get("exe") or "").lower()
                if (exe and path != exe) or (not exe and name != "chrome.exe"):
                    continue
                total += getattr(process.info.get("memory_info"), "rss", 0) or 0
            except Exception:
                continue
        return total / 1024 / 1024

    def chrome_cpu() -> float:
        total = 0.0
        for process in psutil.process_iter(["exe", "name"]):
            try:
                name = (process.info.get("name") or "").lower()
                path = (process.info.get("exe") or "").lower()
                if (exe and path != exe) or (not exe and name != "chrome.exe"):
                    continue
                times = process.cpu_times()
                total += (times.user or 0.0) + (times.system or 0.0)
            except Exception:
                continue
        return total

    before = chrome_rss()
    contexts = []
    started_at = _time.time()
    try:
        async with async_playwright() as pw:
            for _index in range(accounts):
                _browser, context, _fp, _policy = await create_context_with_policy(
                    pw,
                    platform="douyin",
                    account_id=None,
                    headless=True,
                    storage_state={"cookies": [], "origins": []},
                    force_ephemeral=True,
                    allow_shared_browser=True,
                )
                page = await context.new_page()
                try:
                    await page.goto(
                        "https://www.douyin.com", timeout=40000, wait_until="domcontentloaded"
                    )
                except Exception as exc:
                    logger.warning(f"[CapacityProbe] page load failed: {exc}")
                contexts.append(context)

            cpu_start = chrome_cpu()
            await asyncio.sleep(seconds)
            cpu_end = chrome_cpu()
            after = chrome_rss()
    finally:
        for context in contexts:
            try:
                await context.close()
            except Exception:
                pass
        if refs_before == 0:
            try:
                await browser_pool.close_all()
            except Exception:
                pass
        concurrency_controller.release_capacity_probe_lock(probe_token)

    delta = max(0.0, after - before)
    per_account = delta / accounts if accounts else 0.0
    cores = max(0.0, (cpu_end - cpu_start) / max(1.0, _time.time() - started_at - seconds))
    if per_account < 80:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "测速结果异常：页面未真正加载，请检查网络后重试",
                "per_account_mb": round(per_account, 1),
            },
        )

    saved = capacity_module.save_probe(
        per_account,
        samples=accounts,
        note=f"cpu={cores:.2f}cores/{accounts}accounts",
    )
    capacity_module.reset_cache()
    info = capacity_module.describe()
    return {
        "success": True,
        "data": {
            "accounts": accounts,
            "per_account_mb": saved["per_account_mb"],
            "cores_used": round(cores, 2),
            "delta_mb": round(delta, 1),
            "recommended_concurrency": info["recommended_concurrent_accounts"],
            "capacity_note": _capacity_note_text(info),
            "capacity_detail": info,
        },
    }


@router.get("/summary")
async def summary() -> Dict[str, Any]:
    store = _load_store()
    if _reconcile_warmup_records(store):
        _save_store(store)
    running = [row for row in store["records"] if row.get("status") == "running"]
    queued = [row for row in store["records"] if row.get("status") == "queued"]
    with _RUNNING_LOCK:
        active_count = len(_WARMUP_ACTIVE_IDS)
        queued_count = len(_WARMUP_QUEUED_IDS)
    finished = [row for row in store["records"] if row.get("status") == "finished"]
    skipped = [row for row in store["records"] if row.get("status") == "skipped"]
    return {
        "success": True,
        "data": {
            "personas": len(store["personas"]),
            "bindings": len(store["bindings"]),
            "records": len(store["records"]),
            "running": len(running),
            "finished": len(finished),
            "skipped": len(skipped),
            "warmup_concurrency": _get_warmup_max_concurrency(),
            **_capacity_fields(),
            "warmup_active": active_count,
            "warmup_queued": max(queued_count, len(queued)),
            "mode": "accessibility_auto_assist",
        },
    }


@router.put("/queue-config")
async def update_queue_config(payload: WarmupQueueConfigPayload) -> Dict[str, Any]:
    store = _load_store()
    settings_data = store.setdefault("settings", {})
    settings_data["max_concurrency"] = payload.max_concurrency
    _save_store(store)
    _ensure_warmup_dispatcher()
    _notify_warmup_dispatcher()
    return {
        "success": True,
        "data": {
            "warmup_concurrency": payload.max_concurrency,
            "warmup_active": len(_WARMUP_ACTIVE_IDS),
            "warmup_queued": len(_WARMUP_QUEUED_IDS),
        },
    }


@router.get("/douyin-accounts")
async def douyin_accounts() -> Dict[str, Any]:
    return {"success": True, "data": _douyin_accounts()}


@router.get("/accounts")
async def warmup_accounts() -> Dict[str, Any]:
    return {"success": True, "data": _warmup_accounts()}


@router.get("/personas")
async def list_personas() -> Dict[str, Any]:
    store = _load_store()
    personas = sorted((_public_persona(item) for item in store["personas"]), key=lambda item: item.get("sort_order", 0))
    return {"success": True, "data": personas}


@router.post("/personas")
async def create_persona(payload: PersonaPayload) -> Dict[str, Any]:
    store = _load_store()
    now = _now()
    persona = payload.dict()
    persona["id"] = f"persona_{uuid.uuid4().hex[:12]}"
    persona["rules"] = _deep_merge(DEFAULT_RULES, persona.get("rules"))
    persona["created_at"] = now
    persona["updated_at"] = now
    store["personas"].append(persona)
    _save_store(store)
    return {"success": True, "message": "人设已创建", "data": _public_persona(persona)}


@router.patch("/personas/{persona_id}")
async def update_persona(persona_id: str, payload: PersonaPatch) -> Dict[str, Any]:
    store = _load_store()
    persona = _find_by_id(store["personas"], persona_id)
    if not persona:
        raise HTTPException(status_code=404, detail="人设不存在")
    updates = payload.dict(exclude_unset=True)
    if "rules" in updates:
        persona["rules"] = _deep_merge(persona.get("rules") or DEFAULT_RULES, updates.pop("rules"))
    for key, value in updates.items():
        if value is not None:
            persona[key] = value
    persona["updated_at"] = _now()
    _save_store(store)
    return {"success": True, "message": "人设已更新", "data": _public_persona(persona)}


@router.delete("/personas/{persona_id}")
async def delete_persona(persona_id: str) -> Dict[str, Any]:
    store = _load_store()
    if any(binding.get("persona_id") == persona_id for binding in store["bindings"]):
        raise HTTPException(status_code=400, detail="该人设已有账号关联，不能直接删除")
    before = len(store["personas"])
    store["personas"] = [item for item in store["personas"] if item.get("id") != persona_id]
    if len(store["personas"]) == before:
        raise HTTPException(status_code=404, detail="人设不存在")
    _save_store(store)
    return {"success": True, "message": "人设已删除"}


@router.get("/bindings")
async def list_bindings() -> Dict[str, Any]:
    store = _load_store()
    personas = {item["id"]: _public_persona(item) for item in store["personas"]}
    accounts = {item["account_id"]: item for item in _warmup_accounts()}
    rows = []
    changed = False
    for binding in store["bindings"]:
        if binding.get("account_id") not in accounts:
            repaired = _resolve_binding_account(binding)
            if repaired:
                changed = _sync_binding_account(binding, repaired) or changed
                accounts[repaired["account_id"]] = repaired
        row = deepcopy(binding)
        row["persona"] = personas.get(binding.get("persona_id"))
        row["account"] = accounts.get(binding.get("account_id"), {
            "account_id": binding.get("account_id"),
            "name": binding.get("account_name") or "账号已不存在",
            "platform": binding.get("platform") or "douyin",
            "platform_name": PLATFORM_LABELS.get(str(binding.get("platform") or "douyin"), str(binding.get("platform") or "douyin")),
        })
        rows.append(row)
    if changed:
        _save_store(store)
    return {"success": True, "data": rows}


@router.post("/bindings")
async def create_binding(payload: BindingPayload) -> Dict[str, Any]:
    store = _load_store()
    persona = _find_by_id(store["personas"], payload.persona_id)
    if not persona:
        raise HTTPException(status_code=404, detail="人设不存在")

    account = next((item for item in _warmup_accounts() if item["account_id"] == payload.account_id), None)
    if not account:
        raise HTTPException(status_code=400, detail="只能关联已成功登录的抖音、小红书、快手或TikTok账号")

    for binding in store["bindings"]:
        if binding.get("account_id") == payload.account_id:
            raise HTTPException(status_code=400, detail="一个账号只能关联一个人设，请先删除该账号已有的人设关联")

    now = _now()
    platform = str(account.get("platform") or "douyin").lower()
    binding = {
        "id": f"binding_{uuid.uuid4().hex[:12]}",
        "platform": platform,
        "account_id": payload.account_id,
        "account_name": account.get("name") or "",
        "user_id": account.get("user_id") or "",
        "cookie_file": account.get("cookie_file") or account.get("cookieFile") or "",
        "persona_id": payload.persona_id,
        "persona_name": persona.get("name") or "",
        "note": payload.note,
        "enabled": True,
        "created_at": now,
        "updated_at": now,
    }
    store["bindings"].append(binding)
    _save_store(store)
    return {"success": True, "message": "账号已关联人设", "data": binding}


@router.delete("/bindings/{binding_id}")
async def delete_binding(binding_id: str) -> Dict[str, Any]:
    store = _load_store()
    before = len(store["bindings"])
    store["bindings"] = [item for item in store["bindings"] if item.get("id") != binding_id]
    if len(store["bindings"]) == before:
        raise HTTPException(status_code=404, detail="关联记录不存在")
    _save_store(store)
    return {"success": True, "message": "关联已删除"}


@router.get("/records")
async def list_records(
    account_id: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
) -> Dict[str, Any]:
    store = _load_store()
    if _reconcile_warmup_records(store):
        _save_store(store)
    for binding in store["bindings"]:
        _repair_binding_account(store, binding)
    store = _load_store()
    if _reconcile_warmup_records(store):
        _save_store(store)
    rows = list(reversed(store["records"]))
    if account_id:
        rows = [item for item in rows if item.get("account_id") == account_id]
    if status:
        rows = [item for item in rows if item.get("status") == status]
    return {"success": True, "data": rows}


def _running_account_ids(store: Dict[str, Any]) -> set[str]:
    if _reconcile_warmup_records(store):
        _save_store(store)
    return {
        str(record.get("account_id"))
        for record in store.get("records", [])
        if record.get("status") in {"queued", "running"} and record.get("account_id")
    }


def _create_warmup_record(
    binding: Dict[str, Any],
    persona: Dict[str, Any],
    *,
    keyword: str,
    planned_minutes: int,
    active_stage: str,
    warmup_day: int,
    auto_run: bool,
) -> Dict[str, Any]:
    platform = str(binding.get("platform") or "douyin").lower()
    search_template = PLATFORM_SEARCH_URLS.get(platform, PLATFORM_SEARCH_URLS["douyin"])
    search_url = search_template.format(keyword=quote(keyword))
    platform_name = PLATFORM_LABELS.get(platform, platform)
    now = _now()
    return {
        "id": f"warmup_{uuid.uuid4().hex[:12]}",
        "platform": platform,
        "binding_id": binding["id"],
        "account_id": binding["account_id"],
        "account_name": binding.get("account_name") or "",
        "persona_id": persona["id"],
        "persona_name": persona.get("name") or "",
        "keyword": keyword,
        "search_url": search_url,
        "planned_minutes": planned_minutes,
        "active_stage": active_stage,
        "warmup_day": warmup_day,
        "stage_label": _stage_label(active_stage, warmup_day),
        "status": "queued" if auto_run else "pending",
        "run_mode": "auto_assist" if auto_run else "manual_assist",
        "attempt_count": 0,
        "failure_count": 0,
        "max_attempts": 2,
        "queue_position": None,
        "queue_order": None,
        "content_note": "",
        "summary": f"{_stage_label(active_stage, warmup_day)}，自动辅助执行已排队。" if auto_run else f"已生成{platform_name}搜索辅助任务。",
        "action_counts": {
            "view": 0,
            "like": 0,
            "favorite": 0,
            "comment": 0,
            "follow": 0,
        },
        "started_at": "" if auto_run else now,
        "finished_at": "",
        "created_at": now,
        "updated_at": now,
    }


def _resolve_record_start_values(
    persona: Dict[str, Any],
    *,
    platform: str,
    active_stage: str,
    requested_keyword: Optional[str],
    requested_minutes: Optional[int],
) -> tuple[str, int]:
    rules = _public_persona(persona)["rules"]
    keywords = rules.get("copy_library", {}).get("search_keywords") or []
    keyword = (requested_keyword or "").strip() or (keywords[0] if keywords else "")
    if not keyword:
        raise HTTPException(status_code=400, detail="请先在人设文案库中配置搜索关键词")
    stage_key = f"{platform}_{active_stage}"
    stage_rule = (rules.get("rule_sets") or {}).get(stage_key) or (rules.get("rule_sets") or {}).get(f"{platform}_1_3") or rules
    timing = stage_rule.get("timing") or rules.get("timing") or {}
    min_minutes = max(1, _safe_int(timing.get("browse_min_minutes"), 20))
    max_minutes = max(min_minutes, _safe_int(timing.get("browse_max_minutes"), min_minutes))
    planned_minutes = requested_minutes or random.randint(min_minutes, max_minutes)
    return keyword, planned_minutes


def _schedule_warmup_record(record_id: str, *, at_tail: bool = True) -> None:
    """Add one record to the warmup-only FIFO queue."""
    store = _load_store()
    record = _find_by_id(store.get("records", []), record_id)
    if not record:
        return

    global _WARMUP_QUEUE_SEQUENCE
    with _RUNNING_LOCK:
        if record_id in _WARMUP_ACTIVE_IDS or record_id in _WARMUP_QUEUED_IDS:
            return
        _WARMUP_QUEUE_SEQUENCE += 1
        record["queue_order"] = _WARMUP_QUEUE_SEQUENCE
        if at_tail:
            _WARMUP_QUEUE.append(record_id)
        else:
            _WARMUP_QUEUE.appendleft(record_id)
        _WARMUP_QUEUED_IDS.add(record_id)

    record["status"] = "queued"
    record["queue_position"] = None
    record["updated_at"] = _now()
    _save_store(store)
    _refresh_warmup_queue_metadata(store)
    _ensure_warmup_dispatcher()
    _notify_warmup_dispatcher()


def _increment_warmup_attempt(record_id: str) -> int:
    store = _load_store()
    record = _find_by_id(store.get("records", []), record_id)
    if not record:
        return 0
    attempt_count = max(0, _safe_int(record.get("attempt_count"), 0)) + 1
    record["attempt_count"] = attempt_count
    record["updated_at"] = _now()
    _save_store(store)
    return attempt_count


def _increment_warmup_failure(record_id: str) -> int:
    store = _load_store()
    record = _find_by_id(store.get("records", []), record_id)
    if not record:
        return 0
    failure_count = max(0, _safe_int(record.get("failure_count"), 0)) + 1
    record["failure_count"] = failure_count
    record["updated_at"] = _now()
    _save_store(store)
    return failure_count


def _enqueue_warmup_retry(record_id: str, failure_count: int) -> None:
    store = _load_store()
    record = _find_by_id(store.get("records", []), record_id)
    if not record:
        return

    global _WARMUP_QUEUE_SEQUENCE
    with _RUNNING_LOCK:
        if record_id not in _WARMUP_QUEUED_IDS and record_id not in _WARMUP_ACTIVE_IDS:
            _WARMUP_QUEUE_SEQUENCE += 1
            record["queue_order"] = _WARMUP_QUEUE_SEQUENCE
            _WARMUP_QUEUE.append(record_id)
            _WARMUP_QUEUED_IDS.add(record_id)

    record["status"] = "queued"
    record["queue_position"] = None
    record["started_at"] = ""
    record["finished_at"] = ""
    record["summary"] = f"第 {failure_count} 次执行失败，已排到队尾等待重试"
    record["updated_at"] = _now()
    _save_store(store)
    _refresh_warmup_queue_metadata(store)


async def _warmup_dispatcher() -> None:
    logger.info(f"[AccountWarmup] FIFO dispatcher started max_concurrency={_get_warmup_max_concurrency()}")
    event = _ensure_warmup_queue_event()
    while True:
        while True:
            with _RUNNING_LOCK:
                if not _WARMUP_QUEUE or len(_WARMUP_ACTIVE_IDS) >= _get_warmup_max_concurrency():
                    break
                record_id = _WARMUP_QUEUE.popleft()
                _WARMUP_QUEUED_IDS.discard(record_id)
                _WARMUP_ACTIVE_IDS.add(record_id)

            try:
                store = _load_store()
                record = _find_by_id(store.get("records", []), record_id)
            except Exception as exc:
                logger.exception(f"[AccountWarmup] failed to load queued record={record_id}: {exc}")
                with _RUNNING_LOCK:
                    _WARMUP_ACTIVE_IDS.discard(record_id)
                continue
            if not record or record.get("status") != "queued":
                with _RUNNING_LOCK:
                    _WARMUP_ACTIVE_IDS.discard(record_id)
                continue
            record["queue_position"] = None
            record["summary"] = "等待可用并发额度"
            record["updated_at"] = _now()
            try:
                _save_store(store)
                task = asyncio.create_task(_run_warmup_queue_item(record_id))
            except Exception as exc:
                logger.exception(f"[AccountWarmup] failed to dispatch record={record_id}: {exc}")
                with _RUNNING_LOCK:
                    _WARMUP_ACTIVE_IDS.discard(record_id)
                _update_record_fields(
                    record_id,
                    status="failed",
                    summary="养号任务调度失败",
                    content_note=str(exc),
                    finished_at=_now(),
                )
                continue
            with _RUNNING_LOCK:
                _RUNNING_RECORDS[record_id] = task
            logger.info(
                f"[AccountWarmup] start record={record_id} active={len(_WARMUP_ACTIVE_IDS)} "
                f"queued={len(_WARMUP_QUEUED_IDS)}"
            )

        _refresh_warmup_queue_metadata()
        event.clear()
        with _RUNNING_LOCK:
            has_capacity = len(_WARMUP_ACTIVE_IDS) < _get_warmup_max_concurrency()
            has_queued = bool(_WARMUP_QUEUE)
        if has_capacity and has_queued:
            continue
        await event.wait()


def _warmup_lock_identity(record_id: str) -> tuple[str, str]:
    """取该养号记录对应的 (platform, account_id)，用于账号级互斥。"""
    try:
        store = _load_store()
        record = _find_by_id(store.get("records", []), record_id)
    except Exception as exc:
        logger.warning(f"[AccountWarmup] read record identity failed record={record_id}: {exc}")
        return "", ""
    if not record:
        return "", ""
    account_id = str(record.get("account_id") or "").strip()
    account = cookie_manager.get_account_by_id(account_id) if account_id else None
    if not account:
        binding = _find_by_id(store.get("bindings", []), record.get("binding_id", ""))
        if binding:
            account = _repair_binding_account(store, binding)
            if account:
                record.update(
                    account_id=account["account_id"],
                    account_name=account.get("name") or record.get("account_name") or "",
                    platform=account.get("platform") or record.get("platform") or binding.get("platform"),
                    updated_at=_now(),
                )
                _save_store(store)
    return (
        str((account or {}).get("platform") or record.get("platform") or "").strip(),
        str((account or {}).get("account_id") or account_id).strip(),
    )


async def _run_warmup_queue_item(record_id: str) -> None:
    retry_failure_count: Optional[int] = None
    # 与发布任务共用同一把 Redis 账号锁：同一账号同一时刻只允许一个浏览器流程。
    lease = None
    try:
        platform_name, account_id = _warmup_lock_identity(record_id)
        if account_id:
            lease = concurrency_controller.acquire_async(
                platform=platform_name or None,
                account_id=account_id,
                task_type="warmup",
                wait_for_capacity=True,
            )
            try:
                await lease.__aenter__()
            except AccountBusy as busy:
                lease = None
                message = str(busy) or "该账号正在运行中，本轮跳过"
                logger.info(
                    f"[AccountWarmup] skip record={record_id} account={account_id} "
                    f"holder={busy.holder_label or 'unknown'}"
                )
                _update_record_fields(
                    record_id,
                    status="skipped",
                    summary=message,
                    content_note=message,
                    finished_at=_now(),
                )
                return
        _increment_warmup_attempt(record_id)
        await _execute_warmup_record(record_id)
        status = _record_status(record_id)
        if status == "failed":
            failure_count = _increment_warmup_failure(record_id)
            if failure_count < 2 and _record_status(record_id) != "cancelled":
                retry_failure_count = failure_count
            elif _record_status(record_id) != "cancelled":
                _update_record_fields(
                    record_id,
                    summary="任务连续失败两次，已从养号运行队列移除",
                    content_note="已达到最大重试次数，请检查账号、网络或验证状态后重新执行",
                    finished_at=_now(),
                )
    except asyncio.CancelledError:
        if _record_status(record_id) != "cancelled":
            _update_record_fields(
                record_id,
                status="cancelled",
                summary="养号任务已取消",
                finished_at=_now(),
            )
        raise
    except Exception as exc:
        logger.exception(f"[AccountWarmup] queue item failed record={record_id}: {exc}")
        status = _record_status(record_id)
        if status != "cancelled":
            _update_record_fields(
                record_id,
                status="failed",
                summary="自动辅助执行失败",
                content_note=str(exc),
                finished_at=_now(),
            )
            failure_count = _increment_warmup_failure(record_id)
            if failure_count < 2:
                retry_failure_count = failure_count
    finally:
        if lease is not None:
            try:
                await lease.__aexit__(None, None, None)
            except Exception as exc:
                logger.warning(
                    f"[AccountWarmup] release account lease failed record={record_id}: {exc}"
                )
        with _RUNNING_LOCK:
            _WARMUP_ACTIVE_IDS.discard(record_id)
            current = asyncio.current_task()
            if _RUNNING_RECORDS.get(record_id) is current:
                _RUNNING_RECORDS.pop(record_id, None)
        if retry_failure_count is not None and _record_status(record_id) != "cancelled":
            _enqueue_warmup_retry(record_id, retry_failure_count)
        _refresh_warmup_queue_metadata()
        _notify_warmup_dispatcher()


@router.post("/records/start")
async def start_record(payload: RecordStartPayload) -> Dict[str, Any]:
    store = _load_store()
    if _reconcile_warmup_records(store):
        _save_store(store)
    binding = _find_by_id(store["bindings"], payload.binding_id)
    if not binding:
        raise HTTPException(status_code=404, detail="账号关联不存在")
    account = _repair_binding_account(store, binding)
    if not account:
        raise HTTPException(status_code=400, detail="该关联账号已不存在，请重新关联账号和人设")
    persona = _find_by_id(store["personas"], binding.get("persona_id", ""))
    if not persona:
        raise HTTPException(status_code=404, detail="关联的人设不存在")
    if binding.get("account_id") in _running_account_ids(store):
        raise HTTPException(status_code=400, detail="该账号已有养号任务正在运行，请先停止后再启动")

    platform = str(binding.get("platform") or account.get("platform") or "douyin").lower()
    active_stage, warmup_day = _warmup_stage_for_account(store, str(binding.get("account_id") or ""))
    keyword, planned_minutes = _resolve_record_start_values(
        persona,
        platform=platform,
        active_stage=active_stage,
        requested_keyword=None,
        requested_minutes=None,
    )
    block_reason = _validate_record_can_start(
        store,
        persona,
        platform=platform,
        active_stage=active_stage,
        account_id=str(binding.get("account_id") or ""),
        planned_minutes=planned_minutes,
    )
    if block_reason:
        raise HTTPException(status_code=400, detail=block_reason)
    record = _create_warmup_record(
        binding,
        persona,
        keyword=keyword,
        planned_minutes=planned_minutes,
        active_stage=active_stage,
        warmup_day=warmup_day,
        auto_run=payload.auto_run,
    )
    store["records"].append(record)
    _save_store(store)
    if payload.auto_run:
        _schedule_warmup_record(record["id"])
    return {"success": True, "message": "养号辅助任务已创建", "data": record}


@router.post("/records/start-batch")
async def start_records_batch(payload: RecordBatchStartPayload) -> Dict[str, Any]:
    store = _load_store()
    if _reconcile_warmup_records(store):
        _save_store(store)
    running_accounts = _running_account_ids(store)
    seen_accounts: set[str] = set()
    created: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []

    for binding_id in dict.fromkeys(payload.binding_ids):
        binding = _find_by_id(store["bindings"], binding_id)
        if not binding:
            skipped.append({"binding_id": binding_id, "reason": "账号关联不存在"})
            continue
        account = _repair_binding_account(store, binding)
        if not account:
            skipped.append({"binding_id": binding_id, "reason": "该关联账号已不存在，请重新关联账号和人设"})
            continue
        account_id = str(binding.get("account_id") or "")
        if not account_id:
            skipped.append({"binding_id": binding_id, "reason": "账号关联缺少账号ID"})
            continue
        if account_id in running_accounts or account_id in seen_accounts:
            skipped.append({"binding_id": binding_id, "account_id": account_id, "reason": "该账号已有运行中任务"})
            continue
        persona = _find_by_id(store["personas"], binding.get("persona_id", ""))
        if not persona:
            skipped.append({"binding_id": binding_id, "account_id": account_id, "reason": "关联的人设不存在"})
            continue

        platform = str(binding.get("platform") or account.get("platform") or "douyin").lower()
        active_stage, warmup_day = _warmup_stage_for_account(store, account_id)
        try:
            keyword, planned_minutes = _resolve_record_start_values(
                persona,
                platform=platform,
                active_stage=active_stage,
                requested_keyword=None,
                requested_minutes=None,
            )
        except HTTPException as exc:
            skipped.append({"binding_id": binding_id, "account_id": account_id, "reason": str(exc.detail)})
            continue
        block_reason = _validate_record_can_start(
            store,
            persona,
            platform=platform,
            active_stage=active_stage,
            account_id=account_id,
            planned_minutes=planned_minutes,
        )
        if block_reason:
            skipped.append({"binding_id": binding_id, "account_id": account_id, "reason": block_reason})
            continue

        record = _create_warmup_record(
            binding,
            persona,
            keyword=keyword,
            planned_minutes=planned_minutes,
            active_stage=active_stage,
            warmup_day=warmup_day,
            auto_run=payload.auto_run,
        )
        store["records"].append(record)
        created.append(record)
        seen_accounts.add(account_id)

    if skipped:
        for item in skipped:
            logger.warning(
                f"[AccountWarmup] start-batch 跳过账号 binding={item.get('binding_id')} "
                f"account={item.get('account_id') or '-'} reason={item.get('reason')}"
            )

    if not created:
        logger.error(
            f"[AccountWarmup] start-batch 创建失败: message=没有可启动的账号, "
            f"requested={payload.binding_ids}, skipped={skipped}"
        )
        raise HTTPException(status_code=400, detail={"message": "没有可启动的账号", "skipped": skipped})

    _save_store(store)
    if payload.auto_run:
        for record in created:
            _schedule_warmup_record(record["id"])
    return {
        "success": True,
        "message": f"已启动 {len(created)} 个养号任务",
        "data": {"created": created, "skipped": skipped},
    }


@router.post("/records/{record_id}/run")
async def run_record(record_id: str) -> Dict[str, Any]:
    store = _load_store()
    if _reconcile_warmup_records(store):
        _save_store(store)
    record = _find_by_id(store["records"], record_id)
    if not record:
        raise HTTPException(status_code=404, detail="养号记录不存在")
    binding = _find_by_id(store["bindings"], record.get("binding_id", ""))
    if binding:
        account = _repair_binding_account(store, binding)
        if account and record.get("account_id") != account.get("account_id"):
            record["account_id"] = account.get("account_id") or record.get("account_id")
            record["account_name"] = account.get("name") or record.get("account_name") or ""
            record["platform"] = account.get("platform") or record.get("platform") or binding.get("platform")
    if record.get("status") in {"queued", "running"}:
        with _RUNNING_LOCK:
            task = _RUNNING_RECORDS.get(record_id)
            queued = record_id in _WARMUP_QUEUED_IDS
            active = record_id in _WARMUP_ACTIVE_IDS
            if queued or active or (task and not task.done()):
                return {"success": True, "message": "任务已在队列或自动执行中", "data": record}
    account_id = record.get("account_id")
    if account_id and any(
        item.get("id") != record_id and item.get("account_id") == account_id and item.get("status") in {"queued", "running"}
        for item in store["records"]
    ):
        raise HTTPException(status_code=400, detail="该账号已有养号任务正在运行，请先停止后再执行")
    persona = _find_by_id(store["personas"], record.get("persona_id", ""))
    if not persona:
        raise HTTPException(status_code=404, detail="关联的人设不存在")
    platform = str(record.get("platform") or (binding.get("platform") if binding else "") or "douyin").lower()
    active_stage, warmup_day = _warmup_stage_for_account(store, str(account_id or ""))
    keyword, planned_minutes = _resolve_record_start_values(
        persona,
        platform=platform,
        active_stage=active_stage,
        requested_keyword=None,
        requested_minutes=None,
    )
    block_reason = _validate_record_can_start(
        store,
        persona,
        platform=platform,
        active_stage=active_stage,
        account_id=str(account_id or ""),
        planned_minutes=planned_minutes,
        exclude_record_id=record_id,
    )
    if block_reason:
        raise HTTPException(status_code=400, detail=block_reason)
    search_template = PLATFORM_SEARCH_URLS.get(platform, PLATFORM_SEARCH_URLS["douyin"])
    record["status"] = "queued"
    record["run_mode"] = "auto_assist"
    record["attempt_count"] = 0
    record["failure_count"] = 0
    record["max_attempts"] = 2
    record["queue_position"] = None
    record["queue_order"] = None
    record["keyword"] = keyword
    record["search_url"] = search_template.format(keyword=quote(keyword))
    record["planned_minutes"] = planned_minutes
    record["active_stage"] = active_stage
    record["warmup_day"] = warmup_day
    record["stage_label"] = _stage_label(active_stage, warmup_day)
    record["summary"] = f"{_stage_label(active_stage, warmup_day)}，自动辅助执行已排队。"
    record["started_at"] = ""
    record["finished_at"] = ""
    record["updated_at"] = _now()
    _save_store(store)
    _schedule_warmup_record(record_id)
    return {"success": True, "message": "自动辅助执行已启动", "data": record}


@router.post("/records/{record_id}/cancel")
async def cancel_record(record_id: str) -> Dict[str, Any]:
    store = _load_store()
    record = _find_by_id(store["records"], record_id)
    if not record:
        raise HTTPException(status_code=404, detail="养号记录不存在")
    if record["status"] == "cancelled":
        return {"success": True, "message": "养号已停止", "data": record}
    if record["status"] not in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="该养号任务已结束")
    record["status"] = "cancelled"
    record["summary"] = "用户已停止自动辅助执行"
    record["finished_at"] = record.get("finished_at") or _now()
    record["queue_position"] = None
    record["updated_at"] = _now()
    _save_store(store)
    with _RUNNING_LOCK:
        _WARMUP_QUEUED_IDS.discard(record_id)
        remaining = [queued_id for queued_id in _WARMUP_QUEUE if queued_id != record_id]
        _WARMUP_QUEUE.clear()
        _WARMUP_QUEUE.extend(remaining)
        task = _RUNNING_RECORDS.get(record_id)
        if task and not task.done():
            task.cancel()
    _refresh_warmup_queue_metadata()
    _notify_warmup_dispatcher()
    return {"success": True, "message": "已发送停止指令", "data": record}


@router.post("/records/cancel-all")
async def cancel_all_records() -> Dict[str, Any]:
    """Stop all currently queued or running warmup records in one operation."""
    store = _load_store()
    now = _now()
    with _RUNNING_LOCK:
        active_ids = set(_WARMUP_ACTIVE_IDS)
        queued_ids = set(_WARMUP_QUEUED_IDS)

        cancelled_records: List[Dict[str, Any]] = []
        cancelled_ids: set[str] = set()
        for record in store.get("records", []):
            record_id = str(record.get("id") or "")
            if not record_id:
                continue
            if record.get("status") not in {"queued", "running"}:
                continue
            record["status"] = "cancelled"
            record["summary"] = "用户已停止全部养号操作"
            record["finished_at"] = record.get("finished_at") or now
            record["queue_position"] = None
            record["updated_at"] = now
            cancelled_records.append(record)
            cancelled_ids.add(record_id)

        _WARMUP_QUEUE.clear()
        _WARMUP_QUEUED_IDS.clear()
        tasks_to_cancel = [
            task
            for record_id, task in _RUNNING_RECORDS.items()
            if record_id in cancelled_ids and not task.done()
        ]
        for task in tasks_to_cancel:
            task.cancel()

    _save_store(store)
    _refresh_warmup_queue_metadata(store)
    _notify_warmup_dispatcher()
    return {
        "success": True,
        "message": f"已停止 {len(cancelled_records)} 个养号任务",
        "data": {
            "cancelled_count": len(cancelled_records),
            "running_cancelled": sum(1 for record in cancelled_records if record.get("id") in active_ids),
            "queued_cancelled": sum(1 for record in cancelled_records if record.get("id") in queued_ids),
            "records": cancelled_records,
        },
    }


@router.delete("/records/{record_id}")
async def delete_record(record_id: str) -> Dict[str, Any]:
    store = _load_store()
    record = _find_by_id(store["records"], record_id)
    if not record:
        raise HTTPException(status_code=404, detail="养号记录不存在")

    with _RUNNING_LOCK:
        task = _RUNNING_RECORDS.get(record_id)
        if task and not task.done():
            raise HTTPException(status_code=400, detail="任务正在自动执行，请先停止后再删除")
        _RUNNING_RECORDS.pop(record_id, None)
        _WARMUP_QUEUED_IDS.discard(record_id)
        _WARMUP_ACTIVE_IDS.discard(record_id)
        remaining = [queued_id for queued_id in _WARMUP_QUEUE if queued_id != record_id]
        _WARMUP_QUEUE.clear()
        _WARMUP_QUEUE.extend(remaining)

    store["records"] = [item for item in store["records"] if item.get("id") != record_id]
    _save_store(store)
    _refresh_warmup_queue_metadata(store)
    _notify_warmup_dispatcher()
    return {"success": True, "message": "养号记录已删除"}


@router.patch("/records/{record_id}")
async def update_record(record_id: str, payload: RecordPatchPayload) -> Dict[str, Any]:
    store = _load_store()
    record = _find_by_id(store["records"], record_id)
    if not record:
        raise HTTPException(status_code=404, detail="养号记录不存在")

    updates = payload.dict(exclude_unset=True)
    status_value = updates.pop("status", None)
    if status_value:
        if status_value not in {"queued", "running", "finished", "failed", "cancelled"}:
            raise HTTPException(status_code=400, detail="不支持的状态")
        record["status"] = status_value
        if status_value in {"finished", "failed", "cancelled"} and not record.get("finished_at"):
            record["finished_at"] = _now()
    for key, value in updates.items():
        if key == "action_counts" and isinstance(value, dict):
            merged = dict(record.get("action_counts") or {})
            merged.update({k: int(v) for k, v in value.items() if isinstance(v, int)})
            record["action_counts"] = merged
        elif value is not None:
            record[key] = value
    record["updated_at"] = _now()
    _save_store(store)
    return {"success": True, "message": "养号记录已更新", "data": record}
