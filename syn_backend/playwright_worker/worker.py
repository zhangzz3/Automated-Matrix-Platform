"""
Playwright Worker 独立进程
专门处理浏览器自动化任务，与 FastAPI 解耦

架构优势：
1. 独立的事件循环，不受 uvicorn reload 影响
2. 稳定的 Playwright 运行环境
3. 支持长时间运行的浏览器会话
4. 可独立重启，不影响 API 服务
"""
import sys
import asyncio
import os
import platform
import contextlib
import glob
import traceback
import json
import ipaddress
import re
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from urllib.parse import urlparse, parse_qs
from pathlib import Path
from typing import Dict, Any
from loguru import logger
from fastapi import Body, FastAPI
from pydantic import BaseModel, Field
from fastapi.responses import JSONResponse
import uvicorn
from dotenv import load_dotenv
import uuid


def _is_drive_root(path: Path) -> bool:
    try:
        return len(path.parts) <= 1
    except Exception:
        return False


def _looks_like_app_root(path: Path) -> bool:
    if (path / "syn_backend").exists() or (path / "backend").exists():
        return True
    if (path / "synenv").exists() and (path / "browsers").exists():
        return True
    return False


def _search_app_root(start: Path) -> Path | None:
    for candidate in [start, *start.parents]:
        if _is_drive_root(candidate):
            continue
        name = candidate.name.lower()
        if name in {"syn_backend", "backend"}:
            return candidate.parent
        if _looks_like_app_root(candidate):
            return candidate
    return None


def _resolve_app_root() -> Path:
    env_root = os.getenv("SYNAPSE_APP_ROOT") or os.getenv("SYNAPSE_RESOURCES_PATH")
    if env_root:
        return Path(env_root).resolve()
    if getattr(sys, "frozen", False):
        frozen_root = _search_app_root(Path(sys.executable).resolve().parent)
        if frozen_root:
            return frozen_root
    repo_root = _search_app_root(Path(__file__).resolve().parents[1].parent)
    if repo_root:
        return repo_root
    return Path(__file__).resolve().parents[1].parent


_APP_ROOT = _resolve_app_root()


def _resolve_executable_path_legacy_unused() -> str | None:
    # 1. 优先从环境变量读取（Electron 打包模式）
    env_path = os.getenv("LOCAL_CHROME_PATH")
    if env_path and Path(env_path).exists():
        return env_path

    # 2. 从 config.conf 读取（开发模式）
    try:
        from config.conf import LOCAL_CHROME_PATH, APP_ROOT # type: ignore
        if LOCAL_CHROME_PATH:
            p = Path(str(LOCAL_CHROME_PATH))
            if not p.is_absolute():
                p = Path(APP_ROOT) / p
            if p.exists():
                return str(p)
    except Exception:
        pass

    # 3. 兜底：手动检测 browsers 目录
    # 特别针对用户指定的路径模式
    try:
        common_paths = [
            str(_APP_ROOT / "browsers" / "chromium" / "chromium-1161" / "chrome-win" / "chrome.exe"),
            str(_APP_ROOT / "browsers" / "chrome-for-testing" / "chrome-143.0.7499.169" / "chrome-win64" / "chrome.exe"),
            str(_APP_ROOT / "browsers" / "firefox" / "firefox-1495" / "firefox" / "firefox.exe"),
        ]
        for cp in common_paths:
            if Path(cp).exists():
                return cp
    except Exception:
        pass
        
    return None

# 设置正确的事件循环策略（Windows）
# Playwright 需要 asyncio subprocess 支持（Windows 上由 ProactorEventLoop 提供）。
def _resolve_executable_path() -> str | None:
    def _normalize(raw: str | Path | None) -> Path | None:
        if not raw:
            return None
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = _APP_ROOT / candidate
        return candidate.resolve()

    def _is_legacy_bundled_chrome(candidate: Path) -> bool:
        normalized = str(candidate).replace("/", "\\").lower()
        return (
            "\\browsers\\chromium\\chromium-" in normalized
            or "\\browsers\\chrome-for-testing\\" in normalized
        )

    def _find_matching(patterns: tuple[str, ...]) -> Path | None:
        browser_root = _APP_ROOT / "browsers"
        for pattern in patterns:
            matches = sorted(glob.glob(str(browser_root / pattern)))
            if matches:
                return Path(matches[-1]).resolve()
        return None

    preferred_chrome = _find_matching(("chromium/hibbiki-*/Chrome-bin/chrome.exe",))

    env_path = _normalize(os.getenv("LOCAL_CHROME_PATH"))
    if env_path and env_path.exists():
        if preferred_chrome and _is_legacy_bundled_chrome(env_path):
            return str(preferred_chrome)
        return str(env_path)

    try:
        from config.conf import LOCAL_CHROME_PATH, APP_ROOT  # type: ignore

        if LOCAL_CHROME_PATH:
            configured_path = Path(str(LOCAL_CHROME_PATH))
            if not configured_path.is_absolute():
                configured_path = Path(APP_ROOT) / configured_path
            if configured_path.exists():
                if preferred_chrome and _is_legacy_bundled_chrome(configured_path):
                    return str(preferred_chrome)
                return str(configured_path.resolve())
    except Exception:
        pass

    fallback = _find_matching(
        (
            "chromium-*/chrome-win64/chrome.exe",
            "chromium-*/chrome-win/chrome.exe",
            "chromium/hibbiki-*/Chrome-bin/chrome.exe",
            "chromium/chromium-*/chrome-win64/chrome.exe",
            "chromium/chromium-*/chrome-win/chrome.exe",
            "chrome-for-testing/chrome-*/chrome-win64/chrome.exe",
        )
    )
    return str(fallback) if fallback else None


def _resolve_system_chrome_path() -> str | None:
    """Prefer the user's installed Chrome when a visible/interactive creator page is needed."""
    candidates: list[str] = []
    for env_name in (
        "SYNAPSE_SYSTEM_CHROME_PATH",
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
            candidate = Path(raw_path).expanduser()
            key = str(candidate).lower()
            if key in seen:
                continue
            seen.add(key)
            if candidate.is_file():
                return str(candidate)
        except Exception:
            continue
    return None


def _creator_launch_kwargs(*, prefer_system_chrome: bool = True) -> Dict[str, Any]:
    launch_kwargs: Dict[str, Any] = {"args": ["--no-sandbox"]}
    if prefer_system_chrome:
        chrome_path = _resolve_system_chrome_path()
        if chrome_path:
            launch_kwargs["executable_path"] = chrome_path
            logger.info(f"[Worker] Using system Chrome for creator browser: {chrome_path}")
    return launch_kwargs


if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    logger.info("[Worker] Set WindowsProactorEventLoopPolicy for Playwright")

# 添加项目根目录到路径
sys.path.insert(0, str(Path(__file__).parent.parent))

# 加载环境变量（根目录 `.env` 优先，`syn_backend/.env` 作为补充）
_BASE_DIR = Path(__file__).resolve().parent.parent  # syn_backend
_ROOT_ENV = _APP_ROOT / ".env"
if _ROOT_ENV.exists():
    # Keep supervisor/Electron-provided env values authoritative.
    load_dotenv(_ROOT_ENV, override=False)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip().lower()
    if raw in {"1", "true", "yes", "y", "on"}:
        return True
    if raw in {"0", "false", "no", "n", "off"}:
        return False
    return default

# 导入平台适配器
from app_new.platforms.tencent import TencentAdapter
from app_new.platforms.douyin import DouyinAdapter
from app_new.platforms.kuaishou import KuaishouAdapter
from app_new.platforms.xiaohongshu import XiaohongshuAdapter
from app_new.platforms.bilibili import BilibiliAdapter
from app_new.platforms.tiktok import TikTokAdapter
from app_new.platforms.instagram import INSTAGRAM_HOME_URL, InstagramAdapter, inspect_instagram_session
from app_new.platforms.base import LoginStatus

# 创建 FastAPI 应用
app = FastAPI(title="Playwright Worker", version="1.0.0")

# Ensure bundled Playwright Chromium exists on worker host.
@app.on_event("startup")
async def _startup_bootstrap_playwright():
    # 如果已经设置了 LOCAL_CHROME_PATH（Electron 打包模式），跳过 Playwright bootstrap
    local_chrome = _resolve_executable_path()
    if local_chrome:
        logger.info(f"[Worker] Using LOCAL_CHROME_PATH: {local_chrome}")
        logger.info(f"[Worker] Skipping Playwright Chromium bootstrap")
        return

    try:
        from utils.playwright_bootstrap import ensure_playwright_chromium_installed

        auto_install = os.getenv("PLAYWRIGHT_AUTO_INSTALL", "1").strip().lower() not in {"0", "false", "no", "off"}
        r = await asyncio.to_thread(ensure_playwright_chromium_installed, auto_install=auto_install)
        logger.info(f"[Worker] PLAYWRIGHT_BROWSERS_PATH={r.browsers_path}")
        if not r.installed:
            logger.warning(f"[Worker] Chromium not ready: {r.error}")
    except Exception as e:
        logger.warning(f"[Worker] Playwright bootstrap failed (ignored): {e}")

# 全局会话存储
sessions: Dict[str, Dict[str, Any]] = {}
sessions_lock = asyncio.Lock()
_cleanup_task: asyncio.Task | None = None

# 平台适配器映射
PLATFORM_ADAPTERS = {
    "tencent": TencentAdapter,
    "channels": TencentAdapter,  # alias for WeChat Channels
    "douyin": DouyinAdapter,
    "kuaishou": KuaishouAdapter,
    "xiaohongshu": XiaohongshuAdapter,
    "bilibili": BilibiliAdapter,
    "tiktok": TikTokAdapter,
    "tk": TikTokAdapter,
    "instagram": InstagramAdapter,
}


class EnrichAccountRequest(BaseModel):
    platform: str = Field(..., description="平台名称 (tencent/douyin/kuaishou/xiaohongshu/bilibili/tiktok)")
    storage_state: Dict[str, Any] = Field(default_factory=dict, description="Playwright storage_state JSON")
    account_id: str | None = Field(default=None, description="账号ID(用于设备指纹)")
    # None => 使用环境变量 `PLAYWRIGHT_HEADLESS` 的默认值
    headless: bool | None = Field(default=None, description="是否无头模式（None 表示使用 PLAYWRIGHT_HEADLESS）")
    timeout_ms: int = Field(default=30000, description="页面加载超时(ms)")
    proxy: Dict[str, str] | None = Field(default=None, description="可选，显式 Playwright 代理配置")
    disable_proxy: bool = Field(default=False, description="是否明确禁用全部代理并使用本机网络")


class OpenCreatorCenterRequest(BaseModel):
    platform: str = Field(..., description="平台名称 (tencent/channels/douyin/kuaishou/xiaohongshu/bilibili/tiktok)")
    storage_state: Dict[str, Any] = Field(..., description="Playwright storage_state JSON")
    account_id: str | None = Field(default=None, description="账号ID(用于设备指纹)")
    apply_fingerprint: bool = Field(default=True, description="是否应用设备指纹")
    headless: bool | None = Field(default=None, description="是否无头模式（None 表示使用 PLAYWRIGHT_HEADLESS）")
    timeout_ms: int = Field(default=60000, description="页面加载超时(ms)")
    expires_in: int = Field(default=3600, description="会话保留时间(秒)")
    url: str | None = Field(default=None, description="可选，直接打开的 URL")
    proxy: Dict[str, str] | None = Field(default=None, description="可选，显式 Playwright 代理配置")
    disable_proxy: bool = Field(default=False, description="是否明确禁用全部代理并使用本机网络")
    enable_fingerprint_init_script: bool = Field(default=True, description="是否注入指纹初始化脚本")
    enable_stealth_init_script: bool = Field(default=True, description="是否注入 stealth 初始化脚本")
    verify_outbound_ip: bool = Field(default=False, description="是否从同一浏览器进程验证公网出口")
    expected_outbound_ip: str | None = Field(default=None, description="可选，要求匹配的公网出口IP")
    validate_account_video: bool = Field(default=False, description="是否按账号视频页规则校验平台、登录态和目标页面")


class DouyinMusicListRequest(BaseModel):
    storage_state: Dict[str, Any] = Field(default_factory=dict, description="抖音账号 storage_state")
    account_id: str | None = Field(default=None, description="账号ID")
    source: str = Field(default="all", description="recommend/rank/fav/all")
    limit: int = Field(default=20, ge=1, le=50)


class TikTokMusicListRequest(BaseModel):
    storage_state: Dict[str, Any] = Field(default_factory=dict, description="TikTok账号 storage_state")
    account_id: str | None = Field(default=None, description="账号ID")
    image_paths: list[str] = Field(default_factory=list, description="用于建立图文编辑上下文的图片路径")
    source: str = Field(default="all", description="recommend/fav/recent/all")
    limit: int = Field(default=20, ge=1, le=50)


class CreatorSecUidRequest(BaseModel):
    platform: str = Field(..., description="platform name (douyin only)")
    storage_state: Dict[str, Any] = Field(..., description="Playwright storage_state JSON")
    account_id: str | None = Field(default=None, description="account id (fingerprint)")
    headless: bool | None = Field(default=None, description="headless mode (None => env default)")
    timeout_ms: int = Field(default=30000, description="page load timeout (ms)")
    input_selector: str | None = Field(default=None, description="input selector to trigger sec_uid request")


_PLATFORM_PROFILE_URL = {
    "tencent": "https://channels.weixin.qq.com/platform",
    "channels": "https://channels.weixin.qq.com/platform",
    "douyin": "https://creator.douyin.com/creator-micro/home",
    "kuaishou": "https://cp.kuaishou.com/profile",
    "xiaohongshu": "https://creator.xiaohongshu.com/new/home",
    "bilibili": "https://member.bilibili.com/platform/home",
    "tiktok": "https://www.tiktok.com/tiktokstudio/content",
    "tk": "https://www.tiktok.com/tiktokstudio/content",
    "instagram": INSTAGRAM_HOME_URL,
}

_CHANNELS_LOGIN_TEXT_MARKERS = (
    "扫码登录",
    "微信扫码登录",
    "请使用微信扫码",
    "登录后继续",
    "登录后可使用更多功能",
)

_CHANNELS_LOGGED_IN_TEXT_MARKERS = (
    "发表视频",
    "直播管理",
    "数据中心",
    "创作者中心",
    "视频号助手",
)


async def _safe_page_text(page, max_chars: int = 1200) -> str:
    try:
        text = await page.locator("body").inner_text(timeout=3000)
    except Exception:
        return ""
    text = " ".join(text.split())
    return text[:max_chars]


async def _page_has_any_selector(page, selectors: tuple[str, ...]) -> bool:
    for selector in selectors:
        try:
            if await page.locator(selector).count():
                return True
        except Exception:
            continue
    return False


async def _classify_channels_login_state(page) -> tuple[str, str]:
    final_url = page.url or ""
    parsed = urlparse(final_url)
    path = (parsed.path or "/").rstrip("/") or "/"
    page_text = await _safe_page_text(page)

    if "login" in final_url.lower() or (parsed.netloc == "channels.weixin.qq.com" and path in {"/", "/login.html"}):
        return "session_expired", f"Redirected to login entry: {final_url}"

    if any(marker in page_text for marker in _CHANNELS_LOGIN_TEXT_MARKERS):
        return "session_expired", f"Detected login prompt on page: {final_url}"

    if path.startswith("/platform"):
        return "logged_in", f"Reached creator platform page: {final_url}"

    if await _page_has_any_selector(page, ("#finder-uid-copy", ".finder-uniq-id-wrap span", "text=发表视频", "text=直播管理", "text=数据中心")):
        return "logged_in", f"Detected creator console markers on page: {final_url}"

    if any(marker in page_text for marker in _CHANNELS_LOGGED_IN_TEXT_MARKERS):
        return "logged_in", f"Detected creator console text on page: {final_url}"

    return "error", f"Unable to classify channels login state: {final_url}"


def _is_douyin_creator_auth_failure_payload(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    status_values = {
        str(payload.get("status_code") or "").strip(),
        str(payload.get("error_code") or "").strip(),
        str(payload.get("code") or "").strip(),
    }
    if "8" in status_values:
        return True
    message = str(
        payload.get("status_msg")
        or payload.get("message")
        or payload.get("description")
        or payload.get("msg")
        or payload.get("raw")
        or ""
    ).lower()
    return "未登录" in message or "login" in message or "not logged" in message


async def _classify_douyin_creator_login_state(page) -> tuple[str, str]:
    final_url = str(page.url or "")
    if "login" in final_url.lower() or "passport" in final_url.lower():
        return "session_expired", f"Redirected to login entry: {final_url}"

    try:
        probe = await page.evaluate(
            """
            async () => {
                const url = "/web/api/media/user/info/";
                try {
                    const resp = await fetch(url, {
                        method: "GET",
                        credentials: "include",
                        headers: { "accept": "application/json, text/plain, */*" },
                    });
                    const text = await resp.text();
                    let body = {};
                    try {
                        body = text ? JSON.parse(text) : {};
                    } catch {
                        body = { raw: text.slice(0, 500) };
                    }
                    return { http_status: resp.status, body };
                } catch (error) {
                    return { http_status: 0, body: { error: String(error) } };
                }
            }
            """
        )
    except Exception as exc:
        return "error", f"Douyin creator login probe failed: {exc}"

    http_status = int((probe or {}).get("http_status") or 0) if isinstance(probe, dict) else 0
    body = (probe or {}).get("body") if isinstance(probe, dict) else {}
    if not isinstance(body, dict):
        body = {"raw": body}

    if _is_douyin_creator_auth_failure_payload(body) or http_status in {401, 403}:
        message = str(
            body.get("status_msg")
            or body.get("message")
            or body.get("description")
            or body.get("msg")
            or body.get("raw")
            or f"HTTP {http_status}"
        )
        return "session_expired", f"Douyin creator API rejected cookies: {message}"

    if http_status == 200 and (body.get("status_code") == 0 or body.get("error_code") == 0 or body.get("code") == 0):
        return "logged_in", "Douyin creator API returned success"

    page_text = await _safe_page_text(page)
    if any(marker in page_text for marker in ("扫码登录", "验证码登录", "请先登录", "登录后继续")):
        return "session_expired", f"Detected Douyin login prompt on page: {final_url}"

    return "error", f"Unable to confirm Douyin creator login state: HTTP {http_status}"


_TIKTOK_AUTH_COOKIE_NAMES = {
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
}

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
    "tiktok": {name.lower() for name in _TIKTOK_AUTH_COOKIE_NAMES},
}
_ACCOUNT_VIDEO_LOGIN_TEXT = {
    "douyin": ("扫码登录", "验证码登录", "登录后观看", "请先登录"),
    "kuaishou": ("登录即可享受", "登录后查看更多", "扫码登录", "验证码登录", "请先登录"),
    "xiaohongshu": ("登录后查看", "手机号登录", "输入手机号", "获取验证码"),
    "bilibili": ("密码登录", "短信登录", "扫码登录", "请先登录"),
}
_ACCOUNT_VIDEO_CONTENT_SELECTORS = {
    "instagram": ("article", "video", "main img"),
    "douyin": ("video", "[data-e2e*='video']", "#root"),
    "kuaishou": ("video", "[class*='work']", "#app"),
    "xiaohongshu": ("video", ".note-detail-mask", ".note-container", ".note-content", ".interaction-container", "#app"),
    "bilibili": ("#bilibili-player", ".bpx-player-container", "video", "#app"),
}


def _normalize_account_video_platform(platform: str) -> str:
    value = str(platform or "").strip().lower()
    return _ACCOUNT_VIDEO_PLATFORM_ALIASES.get(value, value)


def _account_video_host_matches(platform: str, host: str) -> bool:
    normalized_host = str(host or "").strip().lower().rstrip(".")
    return any(
        normalized_host == domain or normalized_host.endswith(f".{domain}")
        for domain in _ACCOUNT_VIDEO_DOMAINS.get(platform, ())
    )


def _account_video_path_matches(platform: str, path: str) -> bool:
    if platform == "instagram":
        return bool(re.fullmatch(r"/(?:[A-Za-z0-9_.]{1,30}/)?(?:p|reels?)/[A-Za-z0-9_-]+/?", path))
    normalized_path = str(path or "/").lower()
    allowed_prefixes = {
        "douyin": ("/video/", "/note/", "/creator-micro/content/manage"),
        "kuaishou": (
            "/statistics/work/",
            "/statistics/article/detail/",
            "/short-video/",
            "/photo/",
            "/article/manage/video",
        ),
        "xiaohongshu": ("/explore/", "/discovery/item/", "/search_result/", "/new/note-manager"),
        "bilibili": ("/video/",),
        "channels": ("/platform/post/list",),
        "tiktok": ("/tiktokstudio/content",),
    }
    if platform == "tiktok" and re.match(r"^/@[^/]+/video/\d+", normalized_path):
        return True
    return normalized_path.startswith(allowed_prefixes.get(platform, ()))


def _account_video_has_auth_cookie(cookies: list[dict[str, Any]], platform: str) -> bool:
    auth_names = _ACCOUNT_VIDEO_AUTH_COOKIES.get(platform, set())
    now_ts = datetime.now(timezone.utc).timestamp()
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        if str(cookie.get("name") or "").strip().lower() not in auth_names:
            continue
        if not cookie.get("value") or not _account_video_host_matches(platform, cookie.get("domain") or ""):
            continue
        try:
            expires = float(cookie.get("expires", -1) or -1)
        except (TypeError, ValueError):
            expires = -1
        if expires <= 0 or expires > now_ts:
            return True
    return False


def _extract_public_ip(text: str) -> str:
    candidates: list[str] = []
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
        candidates.append(raw_text)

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


async def _verify_browser_outbound_ip(browser) -> str:
    errors: list[str] = []
    verification_context = await browser.new_context()
    try:
        try:
            async with asyncio.timeout(60):
                for check_url in (
                    "https://www.cloudflare.com/cdn-cgi/trace",
                    "https://api.ipify.org?format=json",
                    "https://httpbin.org/ip",
                ):
                    check_page = await verification_context.new_page()
                    try:
                        response = await check_page.goto(
                            check_url,
                            wait_until="domcontentloaded",
                            timeout=15000,
                        )
                        status_code = int(getattr(response, "status", 0) or 0)
                        if status_code and not 200 <= status_code < 400:
                            raise RuntimeError(f"HTTP {status_code}")
                        body_text = await check_page.locator("body").inner_text(timeout=3000)
                        outbound_ip = _extract_public_ip(body_text)
                        if not outbound_ip:
                            raise RuntimeError("响应中未找到公网IP")
                        return outbound_ip
                    except Exception as exc:
                        errors.append(f"{urlparse(check_url).hostname}: {exc}")
                    finally:
                        with contextlib.suppress(Exception):
                            await check_page.close()
        except TimeoutError:
            errors.append("出口验证总耗时超过60秒")
    finally:
        await verification_context.close()

    raise RuntimeError(f"浏览器公网出口验证失败：{'；'.join(errors[-2:])}")


async def _classify_tiktok_login_state(
    page,
    context,
    target_url: str,
    navigation_status: int,
) -> tuple[str, str]:
    final_url = str(page.url or "")
    parsed = urlparse(final_url)
    host = (parsed.hostname or "").lower()
    path = parsed.path or "/"
    target_path = urlparse(target_url).path or "/"

    if not (host == "tiktok.com" or host.endswith(".tiktok.com")):
        return "error", "TikTok页面跳转到了非TikTok地址"
    if "/login" in path.lower():
        return "session_expired", "TikTok页面跳转到了登录入口"
    if navigation_status and not 200 <= navigation_status < 400:
        return "error", f"TikTok页面返回HTTP {navigation_status}"
    if "/video/" in target_path and "/video/" not in path:
        return "error", "TikTok没有停留在目标视频页面"

    try:
        cookies = await context.cookies()
    except Exception:
        cookies = []
    has_auth_cookie = any(
        str(cookie.get("name") or "") in _TIKTOK_AUTH_COOKIE_NAMES
        and bool(cookie.get("value"))
        and (
            str(cookie.get("domain") or "").strip().lower().lstrip(".") == "tiktok.com"
            or str(cookie.get("domain") or "").strip().lower().lstrip(".").endswith(".tiktok.com")
        )
        for cookie in cookies
    )
    if not has_auth_cookie:
        return "session_expired", "TikTok登录Cookie已失效或未加载"

    try:
        dom_state: Dict[str, Any] = {}
        for attempt in range(20):
            dom_state = await page.evaluate(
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
                    studio: document.title.trim() === 'TikTok Studio' &&
                        location.pathname.toLowerCase().startsWith('/tiktokstudio/') &&
                        (document.body?.innerText || '').trim().length > 30,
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
                    ]),
                    probe_counts: {
                        profile_e2e: document.querySelectorAll('[data-e2e*="profile" i]').length,
                        avatar_e2e: document.querySelectorAll('[data-e2e*="avatar" i]').length,
                        account_links: document.querySelectorAll('a[href*="/@"]').length,
                        login_e2e: document.querySelectorAll('[data-e2e*="login" i]').length
                    }
                };
                }"""
            )
            if any(dom_state.get(key) for key in ("profile", "studio", "login_button", "login_form")):
                break
            if attempt < 19 and hasattr(page, "wait_for_timeout"):
                await page.wait_for_timeout(750)
    except Exception as exc:
        return "error", f"TikTok登录DOM检测失败: {exc}"

    if dom_state.get("login_form") or (dom_state.get("login_button") and not dom_state.get("profile")):
        return "session_expired", "TikTok页面未识别到已登录账号"
    if target_path.lower().startswith("/tiktokstudio/") and dom_state.get("studio"):
        return "logged_in", "TikTok Studio登录态已确认"
    if not dom_state.get("profile"):
        logger.warning(f"[Worker] TikTok login marker probe: {dom_state.get('probe_counts') or {}}")
        return "error", "TikTok页面未找到已登录账号标识"
    return "logged_in", "TikTok账号登录态已确认"


async def _classify_bilibili_creator_login_state(
    page,
    context,
    navigation_status: int,
) -> tuple[str, str]:
    """Confirm Bilibili login state with its authenticated navigation API."""
    final_url = str(page.url or "")
    parsed = urlparse(final_url)
    host = (parsed.hostname or "").lower()
    if not _account_video_host_matches("bilibili", host):
        return "error", "B站创作中心页面跳转到了站外地址"
    if "login" in parsed.path.lower() or "passport.bilibili.com" in host:
        return "session_expired", "B站创作中心跳转到了登录入口"
    if navigation_status and not 200 <= navigation_status < 400:
        return "error", f"B站创作中心页面返回HTTP {navigation_status}"

    try:
        cookies = await context.cookies()
    except Exception:
        cookies = []
    if not _account_video_has_auth_cookie(cookies, "bilibili"):
        return "session_expired", "B站登录Cookie已失效或未加载"

    try:
        payload = await page.evaluate(
            """async () => {
                const response = await fetch('https://api.bilibili.com/x/web-interface/nav', {
                    credentials: 'include',
                    headers: { 'Accept': 'application/json, text/plain, */*' }
                });
                let body = null;
                try { body = await response.json(); } catch (_) {}
                return { http_status: response.status, body };
            }"""
        )
    except Exception as exc:
        return "error", f"B站登录态接口检测失败: {exc}"

    http_status = int((payload or {}).get("http_status") or 0)
    body = (payload or {}).get("body") or {}
    if http_status and not 200 <= http_status < 400:
        return "error", f"B站登录态接口返回HTTP {http_status}"
    if not isinstance(body, dict):
        return "error", "B站登录态接口未返回有效数据"
    is_logged_in = bool((body.get("data") or {}).get("isLogin"))
    if int(body.get("code") or 0) == 0 and is_logged_in:
        return "logged_in", "B站登录态接口已确认"
    if int(body.get("code") or 0) in {-101, -111} or not is_logged_in:
        return "session_expired", "B站登录态接口表明账号未登录"
    return "error", f"B站登录态接口返回异常: {body.get('message') or body.get('code') or 'unknown'}"


def _normalize_bilibili_storage_state(storage_state: Any) -> Dict[str, Any]:
    """Convert biliup's saved cookie schema into Playwright storage state.

    Bilibili logins are saved by biliup as ``cookie_info.cookies`` rather than
    Playwright's top-level ``cookies`` list.  Supplying that raw structure to a
    browser context silently creates an empty cookie jar, which used to turn a
    valid account into a false "session expired" result during status checks.
    """
    if not isinstance(storage_state, dict):
        return {}
    if isinstance(storage_state.get("cookies"), list):
        return storage_state
    if not isinstance(storage_state.get("cookie_info"), dict):
        return storage_state

    from uploader.bilibili_uploader.cookie_refresher import to_biliup_cookie_format

    normalized = to_biliup_cookie_format(storage_state)
    cookies = (normalized.get("cookie_info") or {}).get("cookies") or []
    return {"cookies": cookies, "origins": []}


async def _classify_instagram_login_state(page, context, navigation_status: int) -> tuple[str, str]:
    if navigation_status and not 200 <= navigation_status < 400:
        return "error", f"Instagram 页面返回 HTTP {navigation_status}"
    for _ in range(10):
        status, _user_info = await inspect_instagram_session(page, context)
        if status == "logged_in":
            return "logged_in", "Instagram 登录状态已确认"
        if status == "login_required":
            return "session_expired", "Instagram 登录状态已失效，请重新登录"
        if status == "verification":
            return "error", "Instagram 需要人工安全验证，请重新打开登录窗口"
        await asyncio.sleep(0.5)
    return "error", "Instagram 未显示已登录的账号界面"


_CREATOR_LOGIN_TEXT = {
    "kuaishou": (
        "登录即可享受", "登录后查看更多", "扫码登录", "验证码登录", "请先登录", "快手号登录",
    ),
    "xiaohongshu": (
        "登录后查看", "手机号登录", "输入手机号", "获取验证码", "扫码登录", "请先登录",
    ),
}

_CREATOR_LOGGED_IN_TEXT = {
    "kuaishou": ("作品管理", "数据中心", "发布作品", "创作者服务"),
    "xiaohongshu": ("发布笔记", "笔记管理", "数据中心", "创作中心", "账号管理"),
}


async def _classify_creator_login_state(
    platform: str, page, context, target_url: str, navigation_status: int,
) -> tuple[str, str]:
    """Confirm creator-console login state with positive page evidence.

    Creator sites may keep their console URL while showing a login modal, so a
    URL-only check can mark expired cookies as logged in.
    """
    platform = _normalize_account_video_platform(platform)
    final_url = str(page.url or "")
    parsed = urlparse(final_url)
    final_path = parsed.path or "/"

    if platform not in _CREATOR_LOGIN_TEXT:
        return "error", f"当前平台不支持创作中心登录态校验: {platform}"
    if not _account_video_host_matches(platform, parsed.hostname or ""):
        return "error", "创作中心页面跳转到了所属平台之外的地址"
    if navigation_status and not 200 <= navigation_status < 400:
        return "error", f"创作中心页面返回HTTP {navigation_status}"
    if "login" in final_path.lower() or "passport" in final_url.lower():
        return "session_expired", "创作中心跳转到了登录入口"

    try:
        cookies = await context.cookies()
    except Exception:
        cookies = []
    if not _account_video_has_auth_cookie(cookies, platform):
        return "session_expired", "创作中心登录Cookie已失效或未加载"

    try:
        dom_state: Dict[str, Any] = {}
        for attempt in range(12):
            dom_state = await page.evaluate(
                r"""([loginTexts, loggedInTexts]) => {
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
                    const bodyText = (document.body?.innerText || '').replace(/\s+/g, ' ').trim();
                    const loginByText = loginTexts.some((marker) => bodyText.includes(marker));
                    const loginByDom = firstVisible([
                        'form[action*="login" i]', 'iframe[src*="login" i]',
                        '[role="dialog"] input[type="password"]', 'input[placeholder*="手机号"]',
                        '[class*="login" i] input', '[class*="login" i] canvas'
                    ]);
                    const verification = firstVisible([
                        'iframe[src*="captcha" i]', '[id*="captcha" i]', '[class*="captcha" i]'
                    ]) || ['安全验证', '请完成验证', '操作过于频繁'].some((marker) => bodyText.includes(marker));
                    const loggedInByText = loggedInTexts.some((marker) => bodyText.includes(marker));
                    const loggedInByDom = firstVisible([
                        '[class*="avatar" i] img', '[class*="user-info" i]',
                        '[class*="account-info" i]', '[class*="creator" i] [class*="name" i]'
                    ]);
                    return { login: loginByText || loginByDom, verification,
                        logged_in: loggedInByText || loggedInByDom, body_length: bodyText.length };
                }""",
                [list(_CREATOR_LOGIN_TEXT[platform]), list(_CREATOR_LOGGED_IN_TEXT[platform])],
            )
            if dom_state.get("verification") or dom_state.get("login") or dom_state.get("logged_in"):
                break
            if attempt < 11 and hasattr(page, "wait_for_timeout"):
                await page.wait_for_timeout(750)
    except Exception as exc:
        return "error", f"创作中心登录DOM检测失败: {exc}"

    if dom_state.get("verification"):
        return "error", "平台触发了安全验证，需要人工处理"
    if dom_state.get("login"):
        return "session_expired", "创作中心页面显示登录入口，账号登录态已失效"
    if dom_state.get("logged_in"):
        return "logged_in", "创作中心登录态已确认"
    return "error", "创作中心未找到可确认的登录账号标识"


async def _classify_account_video_state(
    platform: str,
    page,
    context,
    target_url: str,
    navigation_status: int,
) -> tuple[str, str]:
    platform = _normalize_account_video_platform(platform)
    if platform == "tiktok":
        return await _classify_tiktok_login_state(page, context, target_url, navigation_status)
    if platform not in _ACCOUNT_VIDEO_DOMAINS:
        return "error", "当前平台不在账号视频校验范围内"

    final_url = str(page.url or "")
    parsed = urlparse(final_url)
    target_path = urlparse(target_url).path or "/"
    final_path = parsed.path or "/"
    if not _account_video_host_matches(platform, parsed.hostname or ""):
        return "error", "视频页面跳转到了所属平台之外的地址"
    if navigation_status and not 200 <= navigation_status < 400:
        return "error", f"视频页面返回HTTP {navigation_status}"
    if "login" in final_path.lower():
        return "session_expired", "视频页面跳转到了登录入口"
    if not _account_video_path_matches(platform, target_path):
        return "error", "目标地址不是受支持的平台视频或作品管理页面"
    if not _account_video_path_matches(platform, final_path):
        return "error", "浏览器没有停留在目标视频或作品管理页面"
    if platform == "instagram" and target_path.rstrip("/").split("/")[-1] != final_path.rstrip("/").split("/")[-1]:
        return "error", "Instagram 跳转到了其他作品"

    try:
        cookies = await context.cookies()
    except Exception:
        cookies = []
    if not _account_video_has_auth_cookie(cookies, platform):
        return "session_expired", "所属账号的登录Cookie已失效或未加载"

    if platform == "channels":
        return await _classify_channels_login_state(page)

    selectors = list(_ACCOUNT_VIDEO_CONTENT_SELECTORS.get(platform, ("body",)))
    login_texts = list(_ACCOUNT_VIDEO_LOGIN_TEXT.get(platform, ()))
    try:
        dom_state: Dict[str, Any] = {}
        for attempt in range(20):
            dom_state = await page.evaluate(
                r"""([contentSelectors, loginTexts]) => {
                    const visible = (el) => {
                        if (!el) return false;
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== 'none' && style.visibility !== 'hidden' &&
                            Number(style.opacity || 1) > 0 && rect.width > 4 && rect.height > 4 &&
                            rect.bottom > 0 && rect.right > 0;
                    };
                    const firstVisible = (items) => items.some((selector) =>
                        Array.from(document.querySelectorAll(selector)).some(visible)
                    );
                    const bodyText = (document.body?.innerText || '').replace(/\s+/g, ' ').trim();
                    const loginByText = loginTexts.some((marker) => bodyText.includes(marker));
                    const loginByDom = firstVisible([
                        'form[action*="login" i]',
                        'iframe[src*="login" i]',
                        '[role="dialog"] input[type="password"]',
                        '[data-e2e*="login" i]',
                        '.login-container',
                        '.login-modal',
                        '.header-login-entry'
                    ]);
                    const verification = firstVisible([
                        'iframe[src*="captcha" i]',
                        '[id*="captcha" i]',
                        '[class*="captcha" i]',
                        '[data-e2e*="verify" i]'
                    ]) || [
                        '安全验证', '请完成验证', '操作过于频繁',
                        'verify to continue', 'security verification'
                    ].some((marker) => bodyText.toLowerCase().includes(marker.toLowerCase()));
                    return {
                        login: loginByText || loginByDom,
                        verification,
                        content: firstVisible(contentSelectors) || bodyText.length > 30,
                        body_length: bodyText.length
                    };
                }""",
                [selectors, login_texts],
            )
            if dom_state.get("verification"):
                return "error", "平台触发了安全验证，需要人工处理"
            if dom_state.get("login"):
                return "session_expired", "平台页面显示登录入口，账号登录态可能已失效"
            if dom_state.get("content"):
                return "logged_in", "账号Cookie和目标视频页面已确认"
            if attempt < 19:
                await page.wait_for_timeout(750)
    except Exception as exc:
        return "error", f"平台视频页面DOM检测失败: {exc}"

    logger.warning(
        f"[Worker] Account video page did not hydrate platform={platform} "
        f"body_length={dom_state.get('body_length', 0)}"
    )
    return "error", "平台视频页面加载不完整，未确认账号登录态"


def _runtime_log_dir(*parts: str) -> Path:
    try:
        from utils.runtime_paths import runtime_logs_dir

        return runtime_logs_dir(*parts)
    except Exception:
        data_dir = os.getenv("SYNAPSE_DATA_DIR")
        root = Path(data_dir) / "logs" if data_dir else Path(__file__).resolve().parents[1] / "logs"
        path = root.joinpath(*parts)
        path.mkdir(parents=True, exist_ok=True)
        return path


def _append_sec_uid_log(message: str) -> None:
    try:
        log_root = _runtime_log_dir()
        stamp = datetime.now(timezone.utc).isoformat()
        with (log_root / "sec_uid_worker.log").open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {message}\n")
    except Exception:
        pass


async def _apply_storage_state(context, storage_state: Dict[str, Any]) -> None:
    if not storage_state:
        return
    cookies = storage_state.get("cookies") or []
    if isinstance(cookies, list) and cookies:
        safe_cookies = [c for c in cookies if isinstance(c, dict)]
        if safe_cookies:
            await context.add_cookies(safe_cookies)

    origins = storage_state.get("origins") or []
    if not isinstance(origins, list) or not origins:
        return
    local_storage_map: Dict[str, Dict[str, str]] = {}
    for origin in origins:
        if not isinstance(origin, dict):
            continue
        origin_url = origin.get("origin")
        if not origin_url:
            continue
        items = {}
        for entry in origin.get("localStorage") or []:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            value = entry.get("value")
            if not name:
                continue
            items[str(name)] = "" if value is None else str(value)
        if items:
            local_storage_map[str(origin_url)] = items
    if not local_storage_map:
        return
    payload = json.dumps(local_storage_map, ensure_ascii=True)
    script = (
        "(() => {"
        f"const itemsByOrigin = {payload};"
        "try {"
        "  const origin = window.location.origin;"
        "  const items = itemsByOrigin[origin];"
        "  if (!items) return;"
        "  for (const [k, v] of Object.entries(items)) {"
        "    try { localStorage.setItem(k, v); } catch (e) {}"
        "  }"
        "} catch (e) {}"
        "})();"
    )
    await context.add_init_script(script)


@app.get("/health")
async def health_check():
    """健康检查"""
    try:
        loop = asyncio.get_running_loop()
        loop_type = loop.__class__.__name__
    except Exception:
        loop_type = "unknown"

    return {
        "status": "ok",
        "service": "playwright-worker",
        "pid": os.getpid(),
        "python": sys.version.split(" ")[0],
        "platform": platform.platform(),
        "event_loop_policy": asyncio.get_event_loop_policy().__class__.__name__,
        "event_loop": loop_type,
    }


@app.get("/debug/playwright")
async def debug_playwright(headless: bool | None = None):
    """
    调试：尝试启动并关闭一次 Chromium，用于定位 Playwright/浏览器环境问题。
    """
    try:
        if headless is None:
            headless = _env_bool("PLAYWRIGHT_HEADLESS", True)
        from utils.playwright_provider import async_playwright

        pw = await async_playwright().start()
        launch_kwargs: Dict[str, Any] = {"headless": headless}
        executable_path = _resolve_executable_path()
        if executable_path:
            launch_kwargs["executable_path"] = executable_path
        browser = await pw.chromium.launch(**launch_kwargs)
        await browser.close()
        await pw.stop()
        return {"success": True}
    except Exception as e:
        err = str(e) or repr(e) or type(e).__name__
        logger.error(f"[Worker] debug_playwright failed: {err}", exc_info=True)
        return JSONResponse(status_code=500, content={"success": False, "error": err})


@app.post("/creator/open")
async def open_creator_center(req: OpenCreatorCenterRequest):
    """
    打开创作者中心（使用 storage_state 复用登录态）。

    说明：该接口会在运行本服务的机器上打开浏览器窗口（headless=false 时）。
    """
    pw = None
    browser = None
    context = None
    page = None
    session_id = None
    try:
        platform_code = (req.platform or "").strip().lower()
        profile_url = (req.url or "").strip() or _PLATFORM_PROFILE_URL.get(platform_code)
        if not profile_url:
            return JSONResponse(status_code=400, content={"success": False, "error": f"Unsupported platform: {req.platform}"})

        caller_has_proxy = bool(
            isinstance(req.proxy, dict)
            and str(req.proxy.get("server") or "").strip()
        )
        if req.validate_account_video and caller_has_proxy == bool(req.disable_proxy):
            return JSONResponse(status_code=400, content={
                "success": False,
                "error": "账号视频浏览器网络模式无效：必须且只能选择绑定代理或本机直连",
            })

        if req.account_id:
            from myUtils.account_network import resolve_account_network

            account_network = resolve_account_network(req.account_id, platform=platform_code)
            account_proxy = account_network.get("proxy")
            if req.proxy and req.proxy != account_proxy:
                logger.warning(
                    f"[Worker] Ignoring caller-supplied proxy for account={req.account_id}; "
                    "using the account-bound network policy"
                )
            req.proxy = account_proxy
            req.disable_proxy = bool(account_network.get("disable_proxy", not account_proxy))
            if account_network.get("mode") == "bound_proxy":
                req.verify_outbound_ip = True
                req.expected_outbound_ip = account_network.get("expected_outbound_ip") or None
            else:
                # 账号解绑/删除代理后，不能沿用调用方或旧会话携带的出口校验参数。
                req.proxy = None
                req.disable_proxy = True
                req.verify_outbound_ip = False
                req.expected_outbound_ip = None
            logger.info(
                f"[Worker] Account network resolved: account={req.account_id} "
                f"mode={account_network.get('mode')} "
                f"proxy={(req.proxy or {}).get('server') or '-'} "
                f"verify_outbound_ip={req.verify_outbound_ip}"
            )

        headless = req.headless
        if headless is None:
            headless = _env_bool("PLAYWRIGHT_HEADLESS", True)

        from utils.playwright_provider import async_playwright
        from myUtils.playwright_context_factory import create_context_with_policy

        # Creator center is more stable in a clean ephemeral context.
        # Reuse storage_state for login, but avoid the per-account persistent profile.
        pw = await async_playwright().start()

        # Close stale creator-center sessions for the same account/platform first.
        existing_session_id = None
        if req.account_id:
            async with sessions_lock:
                for sid, sess in sessions.items():
                    if (
                        sess.get("type") == "creator_center"
                        and sess.get("account_id") == req.account_id
                        and sess.get("platform") == platform_code
                    ):
                        existing_session_id = sid
                        break

        if existing_session_id:
            logger.warning(
                f"[Worker] Account {req.account_id} already has session {existing_session_id}, closing old session first"
            )
            try:
                async with sessions_lock:
                    old_sess = sessions.pop(existing_session_id, None)
                if old_sess:
                    with contextlib.suppress(Exception):
                        if old_sess.get("page"):
                            await old_sess["page"].close()
                    with contextlib.suppress(Exception):
                        if old_sess.get("context"):
                            await old_sess["context"].close()
                    with contextlib.suppress(Exception):
                        browser_obj = old_sess.get("browser")
                        if browser_obj:
                            await browser_obj.close()
                    with contextlib.suppress(Exception):
                        if old_sess.get("pw"):
                            await old_sess["pw"].stop()
                    await asyncio.sleep(1)
                    logger.info(f"[Worker] Old session {existing_session_id} closed successfully")
            except Exception as e:
                logger.error(f"[Worker] Failed to close old session: {e}")

        launch_kwargs = _creator_launch_kwargs(prefer_system_chrome=True)
        if req.proxy:
            launch_kwargs["proxy"] = req.proxy

        browser, context, fingerprint, _ = await create_context_with_policy(
            pw,
            platform=platform_code,
            account_id=req.account_id if req.apply_fingerprint else None,
            headless=headless,
            storage_state=req.storage_state,
            force_ephemeral=True,
            disable_proxy=req.disable_proxy,
            ignore_policy_proxy=True,
            enable_fingerprint_init_script=req.enable_fingerprint_init_script,
            enable_stealth_init_script=req.enable_stealth_init_script,
            require_fingerprint=bool(
                req.apply_fingerprint
                and (req.validate_account_video or platform_code in {"tiktok", "tk"})
            ),
            launch_kwargs=launch_kwargs,
        )

        outbound_ip = ""
        if req.verify_outbound_ip:
            if not req.proxy:
                raise RuntimeError("未提供账号绑定代理，已停止浏览器出口验证")
            outbound_ip = await _verify_browser_outbound_ip(browser)
            expected_outbound_ip = str(req.expected_outbound_ip or "").strip()
            if expected_outbound_ip and outbound_ip != expected_outbound_ip:
                raise RuntimeError("浏览器公网出口与账号绑定代理不一致，已停止打开视频")
            logger.info("[Worker] Browser outbound IP verified for account-bound proxy")

        # 对于持久化上下文，复用已有的页面而不是创建新页面（避免 about:blank）
        pages = context.pages
        if pages:
            page = pages[0]
            logger.info(f"[Worker] Reusing existing page: {page.url}")
            navigation_response = await page.goto(profile_url, wait_until="domcontentloaded", timeout=req.timeout_ms)
        else:
            page = await context.new_page()
            logger.info(f"[Worker] Created new page, navigating to {profile_url}")
            navigation_response = await page.goto(profile_url, wait_until="domcontentloaded", timeout=req.timeout_ms)

        if req.validate_account_video or platform_code in {"tiktok", "tk"}:
            await page.wait_for_timeout(1000)

        # 🔧 调试：记录最终的页面 URL 和 Cookie 数量
        final_url = page.url
        final_cookies = await context.cookies()
        logger.info(f"[Worker] Page loaded: url={final_url}, cookies={len(final_cookies)}")

        navigation_status = int(getattr(navigation_response, "status", 0) or 0)
        if req.validate_account_video:
            login_state, login_reason = await _classify_account_video_state(
                platform_code,
                page,
                context,
                profile_url,
                navigation_status,
            )
        elif platform_code in {"tiktok", "tk"}:
            login_state, login_reason = await _classify_tiktok_login_state(
                page,
                context,
                profile_url,
                navigation_status,
            )
        elif platform_code == "instagram":
            login_state, login_reason = await _classify_instagram_login_state(page, context, navigation_status)
        else:
            login_state, login_reason = "not_checked", ""

        if login_state not in {"logged_in", "not_checked"}:
            if login_state == "error":
                with contextlib.suppress(Exception):
                    safe_platform = _normalize_account_video_platform(platform_code) or "unknown"
                    screenshot_path = _runtime_log_dir("account_video_open_errors") / f"{safe_platform}_login_check_failed.png"
                    screenshot_path.parent.mkdir(parents=True, exist_ok=True)
                    await page.screenshot(path=str(screenshot_path), full_page=False)
                    logger.warning(f"[Worker] Account video login-check screenshot saved: {screenshot_path}")
            with contextlib.suppress(Exception):
                await page.close()
            with contextlib.suppress(Exception):
                await context.close()
            with contextlib.suppress(Exception):
                await browser.close()
            with contextlib.suppress(Exception):
                await pw.stop()
            return JSONResponse(status_code=401 if login_state == "session_expired" else 502, content={
                "success": False,
                "error": "账号登录状态已失效，请重新登录该账号" if login_state == "session_expired" else "平台视频页面校验失败",
                "detail": login_reason,
            })

        if not req.validate_account_video and platform_code in ["channels", "tencent"]:
            channels_state, channels_reason = await _classify_channels_login_state(page)
            if channels_state != "logged_in":
                logger.error(f"[Worker] WeChat Channels login check failed: {channels_reason}")
                try:
                    screenshot_path = _runtime_log_dir() / f"channels_login_redirect_{req.account_id}.png"
                    await page.screenshot(path=str(screenshot_path), full_page=False)
                    logger.info(f"[Worker] Screenshot saved: {screenshot_path}")
                except Exception:
                    pass
                with contextlib.suppress(Exception):
                    await page.close()
                with contextlib.suppress(Exception):
                    await context.close()
                with contextlib.suppress(Exception):
                    await browser.close()
                with contextlib.suppress(Exception):
                    await pw.stop()
                return JSONResponse(status_code=401 if channels_state == "session_expired" else 500, content={
                    "success": False,
                    "error": "Login required: cookies may be expired or invalid" if channels_state == "session_expired" else "Unable to confirm creator login state",
                    "detail": channels_reason
                })

        # 🔧 视频号特殊检查：如果跳转到登录页，立即返回错误
        if not req.validate_account_video and platform_code in ["channels", "tencent"]:
            # 检查是否在登录页
            if "login" in final_url.lower() or final_url == "https://channels.weixin.qq.com/":
                logger.error(f"[Worker] WeChat Channels redirected to login page, cookies may be invalid")
                # 截图保存（用于调试）
                try:
                    screenshot_path = _runtime_log_dir() / f"channels_login_redirect_{req.account_id}.png"
                    await page.screenshot(path=str(screenshot_path), full_page=False)
                    logger.info(f"[Worker] Screenshot saved: {screenshot_path}")
                except Exception:
                    pass
                # 清理并返回错误
                with contextlib.suppress(Exception):
                    await page.close()
                with contextlib.suppress(Exception):
                    await context.close()
                with contextlib.suppress(Exception):
                    await browser.close()
                with contextlib.suppress(Exception):
                    await pw.stop()
                return JSONResponse(status_code=401, content={
                    "success": False,
                    "error": "Login required: cookies may be expired or invalid",
                    "detail": f"Redirected to {final_url}"
                })

        if not req.validate_account_video and platform_code == "bilibili":
            current_url = (page.url or "").lower()
            if "passport.bilibili.com" in current_url or "passport.bilibili" in current_url:
                with contextlib.suppress(Exception):
                    await page.close()
                with contextlib.suppress(Exception):
                    await context.close()
                with contextlib.suppress(Exception):
                    await browser.close()
                with contextlib.suppress(Exception):
                    await pw.stop()
                return JSONResponse(status_code=401, content={"success": False, "error": "Login required"})

        session_id = f"creator_{uuid.uuid4().hex[:12]}"
        now = asyncio.get_running_loop().time()
        async with sessions_lock:
            sessions[session_id] = {
                "type": "creator_center",
                "created_at": now,
                "expires_in": float(req.expires_in),
                "pw": pw,
                "browser": browser,
                "context": context,
                "page": page,
                "profile_url": profile_url,
                "persistent": False,
                "account_id": req.account_id,
                "platform": platform_code,
            }

        logger.info(f"[Worker] Creator center opened: platform={platform_code} session={session_id}")
        return {
            "success": True,
            "data": {
                "session_id": session_id,
                "url": final_url,
                "outbound_ip": outbound_ip,
                "fingerprint_status": "stable" if fingerprint else "not_requested",
                "login_status": login_state,
            },
        }

    except asyncio.CancelledError:
        logger.warning("[Worker] Open creator center cancelled; cleaning browser resources")

        async def _cleanup_cancelled_open() -> None:
            if session_id:
                try:
                    async with sessions_lock:
                        sessions.pop(session_id, None)
                except (Exception, asyncio.CancelledError):
                    pass
            for resource, method_name in (
                (page, "close"),
                (context, "close"),
                (browser, "close"),
                (pw, "stop"),
            ):
                if not resource:
                    continue
                try:
                    await getattr(resource, method_name)()
                except (Exception, asyncio.CancelledError):
                    pass

        cleanup_task = asyncio.create_task(_cleanup_cancelled_open())
        try:
            await asyncio.shield(cleanup_task)
        except (Exception, asyncio.CancelledError):
            pass
        raise
    except Exception as e:
        err = str(e) or repr(e) or type(e).__name__
        logger.error(f"[Worker] Open creator center failed: {err}", exc_info=True)
        if session_id:
            with contextlib.suppress(Exception):
                async with sessions_lock:
                    sessions.pop(session_id, None)
        with contextlib.suppress(Exception):
            if page:
                await page.close()
        with contextlib.suppress(Exception):
            if context:
                await context.close()
        with contextlib.suppress(Exception):
            if browser:
                await browser.close()
        with contextlib.suppress(Exception):
            if pw:
                await pw.stop()
        return JSONResponse(status_code=500, content={"success": False, "error": err})


@app.post("/creator/sec-uid")
async def fetch_creator_sec_uid(req: CreatorSecUidRequest):
    """Fetch Douyin sec_uid by opening creator center with storage_state."""
    try:
        platform_code = (req.platform or "").strip().lower()
        if platform_code != "douyin":
            return JSONResponse(status_code=400, content={"success": False, "error": "sec_uid only supported for douyin"})

        profile_url = _PLATFORM_PROFILE_URL.get(platform_code)
        if not profile_url:
            return JSONResponse(status_code=400, content={"success": False, "error": "Missing profile url"})

        from utils.playwright_provider import async_playwright
        from myUtils.playwright_context_factory import create_context_with_policy

        headless = req.headless if req.headless is not None else _env_bool("PLAYWRIGHT_HEADLESS", True)
        _append_sec_uid_log(f"start account_id={req.account_id} headless={headless} url={profile_url}")
        pw = await async_playwright().start()
        browser = None
        context = None
        try:
            launch_kwargs = {"args": ["--no-sandbox"]}
            if platform_code in {"tiktok", "tk"}:
                for chrome_path in (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                ):
                    if chrome_path.is_file():
                        launch_kwargs = {
                            "executable_path": str(chrome_path),
                            "args": ["--no-sandbox", "--disable-quic", "--disable-http2"],
                        }
                        break

            browser, context, _, _ = await create_context_with_policy(
                pw,
                platform=platform_code,
                account_id=req.account_id,
                headless=headless,
                storage_state=req.storage_state,
                force_ephemeral=bool(req.storage_state),
                launch_kwargs=launch_kwargs,
            )
            _append_sec_uid_log("context created")
            page = await context.new_page()
            sec_uid_future: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()

            async def _capture_from_response(resp) -> None:
                try:
                    url = resp.url
                    if "/aweme/v1/creator/check/user/" in url:
                        qs = parse_qs(urlparse(url).query)
                        sec_uid_val = (qs.get("sec_uid") or [None])[0]
                        if sec_uid_val and not sec_uid_future.done():
                            sec_uid_future.set_result(sec_uid_val)
                        return
                    if "/passport/user_info/get_sec_ts/" in url:
                        data = await resp.json()
                        if isinstance(data, dict):
                            for key in ("sec_uid", "secUid"):
                                sec_uid_val = data.get(key)
                                if sec_uid_val and not sec_uid_future.done():
                                    sec_uid_future.set_result(str(sec_uid_val))
                                    return
                            user_info = data.get("user_info")
                            if isinstance(user_info, dict):
                                for key in ("sec_uid", "secUid"):
                                    sec_uid_val = user_info.get(key)
                                    if sec_uid_val and not sec_uid_future.done():
                                        sec_uid_future.set_result(str(sec_uid_val))
                                        return
                except Exception:
                    pass

            def _on_response(resp) -> None:
                asyncio.create_task(_capture_from_response(resp))

            page.on("response", _on_response)
            _append_sec_uid_log("response listener attached")

            await page.goto(profile_url, timeout=req.timeout_ms, wait_until="domcontentloaded")
            _append_sec_uid_log(f"page loaded url={page.url}")
            await asyncio.sleep(0.2)

            sec_uid = None
            try:
                sec_uid = await asyncio.wait_for(sec_uid_future, timeout=1.2)
            except Exception:
                sec_uid = None

            _append_sec_uid_log(f"done sec_uid={sec_uid}")
            return {"success": True, "data": {"sec_uid": sec_uid}}
        finally:
            with contextlib.suppress(Exception):
                if context:
                    await context.close()
            with contextlib.suppress(Exception):
                if browser:
                    await browser.close()
            with contextlib.suppress(Exception):
                await pw.stop()
    except Exception as e:
        err = str(e) or type(e).__name__
        _append_sec_uid_log(f"error {err} traceback={traceback.format_exc()}")
        logger.error(f"[Worker] fetch_creator_sec_uid failed: {err}", exc_info=True)
        return JSONResponse(status_code=500, content={"success": False, "error": err})


class CheckLoginStatusRequest(BaseModel):
    """检查账号登录状态请求"""
    account_ids: list[str] | None = Field(default=None, description="账号ID列表(为空则检查下一批)")
    batch_size: int = Field(default=5, ge=1, le=100, description="批量检查数量")


@app.post("/creator/check-login-status")
async def check_login_status_batch(req: CheckLoginStatusRequest):
    """
    批量检查账号登录状态（高并发，直接在Worker内部实现）

    - 如果提供 account_ids，则检查指定账号
    - 如果不提供，则使用轮询策略检查下一批账号
    - 使用高并发 asyncio.gather() 检查
    - 完全在Worker内部实现，无需调用外部 login_status_checker
    """
    try:
        if req.account_ids:
            # 指定账号检查
            logger.info(f"[Worker] 检查指定账号登录状态: {req.account_ids}")
            stats = await _check_specific_accounts_status(req.account_ids)
        else:
            # 轮询策略检查 - 直接在Worker内部实现
            logger.info(f"[Worker] 轮询检查下一批账号登录状态 (batch_size={req.batch_size})")
            stats = await _check_batch_accounts_rotation(batch_size=req.batch_size)

        return {
            "success": True,
            "logged_in": stats["logged_in"],
            "session_expired": stats["session_expired"],
            "errors": stats["errors"],
            "details": stats["details"],
        }

    except Exception as e:
        err = str(e) or type(e).__name__
        logger.error(f"[Worker] check_login_status_batch failed: {err}", exc_info=True)
        return JSONResponse(status_code=500, content={"success": False, "error": err})


async def _check_batch_accounts_rotation(batch_size: int = 5) -> dict:
    """轮询检查下一批账号（直接在Worker内部实现）"""
    from myUtils.cookie_manager import cookie_manager
    from myUtils.login_status_checker import login_status_checker

    # 使用 login_status_checker 的轮询索引
    batch = login_status_checker.get_next_batch_accounts(batch_size)

    if not batch:
        return {
            "checked": 0,
            "logged_in": 0,
            "session_expired": 0,
            "errors": 0,
            "skipped": 0,
            "details": [],
        }

    logger.info(f"[Worker] 开始轮询检查 {len(batch)} 个账号 (直接在Worker内部)")

    # 高并发检查 - 直接调用 Worker 内部方法
    tasks = [
        _check_single_account_login_worker(
            account_id=acc.get("account_id"),
            platform=acc.get("platform"),
            cookie_file=acc.get("cookie_file"),
        )
        for acc in batch
    ]

    results = await asyncio.gather(*tasks, return_exceptions=True)

    # 处理结果
    processed_results = []
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            account = batch[i]
            processed_results.append({
                "account_id": account.get("account_id"),
                "platform": account.get("platform"),
                "login_status": "error",
                "error": str(result),
            })
            logger.error(f"[Worker] 检查异常: {account.get('account_id')} - {result}")
        else:
            processed_results.append(result)

    # 统计结果
    stats = {
        "checked": len(processed_results),
        "logged_in": sum(1 for r in processed_results if r["login_status"] == "logged_in"),
        "session_expired": sum(1 for r in processed_results if r["login_status"] == "session_expired"),
        "errors": sum(1 for r in processed_results if r["login_status"] == "error"),
        "skipped": sum(1 for r in processed_results if r["login_status"] == "skipped"),
        "details": processed_results,
    }

    logger.info(
        f"[Worker] 轮询检查完成: "
        f"总数={stats['checked']}, 在线={stats['logged_in']}, "
        f"掉线={stats['session_expired']}, 错误={stats['errors']}, 跳过={stats['skipped']}"
    )

    return stats


async def _check_single_account_login_worker(account_id: str, platform: str, cookie_file: str) -> dict:
    """Check a single account login status inside the worker."""
    import json
    import random
    from myUtils.cookie_manager import cookie_manager
    from myUtils.account_network import resolve_account_network

    result = {
        "account_id": account_id,
        "platform": platform,
        "login_status": "unknown",
        "error": None,
    }

    creator_urls = {
        "douyin": "https://creator.douyin.com/creator-micro/home",
        "xiaohongshu": "https://creator.xiaohongshu.com/new/home",
        "kuaishou": "https://cp.kuaishou.com/profile",
        "channels": "https://channels.weixin.qq.com/platform/home",
        "tencent": "https://channels.weixin.qq.com/platform/home",
        "bilibili": "https://member.bilibili.com/platform/home",
        "tiktok": "https://www.tiktok.com/tiktokstudio/content",
        "tk": "https://www.tiktok.com/tiktokstudio/content",
        "instagram": INSTAGRAM_HOME_URL,
    }

    creator_url = creator_urls.get(platform)
    if not creator_url:
        result["login_status"] = "error"
        result["error"] = f"Unsupported platform: {platform}"
        return result

    cookie_file_path = cookie_manager._resolve_cookie_path(cookie_file)
    if not cookie_file_path.exists():
        result["login_status"] = "error"
        result["error"] = "Cookie file not found"
        return result

    try:
        with open(cookie_file_path, "r", encoding="utf-8") as f:
            storage_state = json.load(f)
        if platform == "bilibili":
            storage_state = _normalize_bilibili_storage_state(storage_state)
    except Exception as e:
        result["login_status"] = "error"
        result["error"] = f"Failed to read cookie file: {e}"
        return result

    browser = None
    context = None
    page = None
    pw = None
    try:
        from utils.playwright_provider import async_playwright
        from myUtils.playwright_context_factory import create_context_with_policy

        network = resolve_account_network(account_id, account_file=cookie_file, platform=platform)
        launch_kwargs = _creator_launch_kwargs(prefer_system_chrome=True)
        if network.get("proxy"):
            launch_kwargs["proxy"] = network["proxy"]

        pw = await async_playwright().start()
        browser, context, _, _ = await create_context_with_policy(
            pw,
            platform=platform,
            account_id=None,
            headless=True,
            storage_state=storage_state,
            force_ephemeral=True,
            disable_proxy=platform == "instagram" and bool(network.get("disable_proxy")),
            ignore_policy_proxy=bool(network.get("proxy")),
            launch_kwargs=launch_kwargs,
        )

        page = await context.new_page()
        logger.info(f"[Worker] Checking {platform} account: {account_id}")
        response = await page.goto(creator_url, wait_until="domcontentloaded", timeout=30000)

        await asyncio.sleep(random.uniform(1, 2))
        final_url = page.url
        navigation_status = int(getattr(response, "status", 0) or 0)
        result["final_url"] = final_url

        if platform == "douyin":
            login_state, reason = await _classify_douyin_creator_login_state(page)
            result["login_status"] = "logged_in" if login_state == "logged_in" else "session_expired" if login_state == "session_expired" else "error"
            result["error"] = None if result["login_status"] == "logged_in" else reason
        elif platform in {"channels", "tencent"}:
            login_state, reason = await _classify_channels_login_state(page)
            result["login_status"] = "logged_in" if login_state == "logged_in" else "session_expired" if login_state == "session_expired" else "error"
            result["error"] = None if result["login_status"] == "logged_in" else reason
        elif platform == "bilibili":
            login_state, reason = await _classify_bilibili_creator_login_state(
                page, context, navigation_status
            )
            result["login_status"] = "logged_in" if login_state == "logged_in" else "session_expired" if login_state == "session_expired" else "error"
            result["error"] = None if result["login_status"] == "logged_in" else reason
        else:
            if platform in {"tiktok", "tk"}:
                login_state, reason = await _classify_tiktok_login_state(
                    page, context, creator_url, navigation_status
                )
            elif platform == "instagram":
                login_state, reason = await _classify_instagram_login_state(page, context, navigation_status)
            else:
                login_state, reason = await _classify_creator_login_state(
                    platform, page, context, creator_url, navigation_status
                )
            result["login_status"] = "logged_in" if login_state == "logged_in" else "session_expired" if login_state == "session_expired" else "error"
            result["error"] = None if result["login_status"] == "logged_in" else reason

        if result["login_status"] == "logged_in":
            logger.info(f"[Worker] Account {account_id} ({platform}) is logged in")
        elif result["login_status"] == "session_expired":
            logger.warning(f"[Worker] Account {account_id} ({platform}) session expired")
        else:
            logger.error(f"[Worker] Account {account_id} ({platform}) status check failed: {result['error']}")

    except Exception as e:
        result["login_status"] = "error"
        result["error"] = str(e)
        logger.error(f"[Worker] {account_id} check failed: {e}")
    finally:
        try:
            if page:
                await page.close()
            if context:
                await context.close()
            if browser:
                await browser.close()
            if pw:
                await pw.stop()
        except Exception as e:
            logger.warning(f"[Worker] Cleanup failed: {e}")

    if result["login_status"] in {"logged_in", "session_expired", "error"}:
        try:
            from myUtils.login_status_checker import login_status_checker

            if not login_status_checker.update_login_status(account_id, platform, result["login_status"]):
                result["login_status"] = "error"
                result["error"] = "登录状态写入失败，未使用可能过期的检测结果"
        except Exception as e:
            result["login_status"] = "error"
            result["error"] = f"登录状态写入失败: {e}"
            logger.warning(f"[Worker] Failed to persist login status for {account_id}: {e}")

    return result


async def _check_specific_accounts_status(account_ids: list[str]) -> dict:
    """检查指定账号的登录状态(高并发，直接在Worker内部实现)"""
    from myUtils.cookie_manager import cookie_manager

    # 获取指定账号信息
    all_accounts = cookie_manager.list_flat_accounts()
    target_accounts = [
        acc for acc in all_accounts
        if acc.get("account_id") in account_ids
    ]

    if not target_accounts:
        return {
            "checked": 0,
            "logged_in": 0,
            "session_expired": 0,
            "errors": 0,
            "skipped": 0,
            "details": [],
        }

    count_text = f"{len(target_accounts)} 个账号" if len(target_accounts) > 1 else "账号"
    logger.info(f"[Worker] 开始检查指定的 {count_text}: {[a.get('account_id') for a in target_accounts]}")

    # 并发检查（多个账号时才并发）
    tasks = [
        _check_single_account_login_worker(
            account_id=acc.get("account_id"),
            platform=acc.get("platform"),
            cookie_file=acc.get("cookie_file"),
        )
        for acc in target_accounts
    ]

    results = await asyncio.gather(*tasks, return_exceptions=True)

    # 处理结果
    processed_results = []
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            account = target_accounts[i]
            processed_results.append({
                "account_id": account.get("account_id"),
                "platform": account.get("platform"),
                "login_status": "error",
                "error": str(result),
            })
            logger.error(f"[Worker] 检查异常: {account.get('account_id')} - {result}")
        else:
            processed_results.append(result)

    # 统计结果
    stats = {
        "checked": len(processed_results),
        "logged_in": sum(1 for r in processed_results if r["login_status"] == "logged_in"),
        "session_expired": sum(1 for r in processed_results if r["login_status"] == "session_expired"),
        "errors": sum(1 for r in processed_results if r["login_status"] == "error"),
        "skipped": sum(1 for r in processed_results if r["login_status"] == "skipped"),
        "details": processed_results,
    }

    logger.info(
        f"[Worker] 指定账号检查完成: "
        f"总数={stats['checked']}, 在线={stats['logged_in']}, "
        f"掉线={stats['session_expired']}, 错误={stats['errors']}, 跳过={stats['skipped']}"
    )

    return stats


@app.delete("/creator/close/{session_id}")
async def close_creator_center(session_id: str):
    try:
        async with sessions_lock:
            s = sessions.get(session_id)
        if not s:
            return JSONResponse(status_code=404, content={"success": False, "error": "Session not found"})

        await _cleanup_session(session_id, s)
        async with sessions_lock:
            sessions.pop(session_id, None)
        return {"success": True}
    except Exception as e:
        err = str(e) or type(e).__name__
        logger.error(f"[Worker] Close creator center failed: {err}", exc_info=True)
        return JSONResponse(status_code=500, content={"success": False, "error": err})


async def _cleanup_session(session_id: str, session: Dict[str, Any]) -> None:
    # Creator-center sessions own their Playwright lifecycle.
    if session.get("type") == "creator_center":
        page = session.get("page")
        context = session.get("context")
        browser = session.get("browser")
        pw = session.get("pw")
        with contextlib.suppress(Exception):
            if page:
                await page.close()
        with contextlib.suppress(Exception):
            if context:
                await context.close()
        with contextlib.suppress(Exception):
            if browser:
                await browser.close()
        with contextlib.suppress(Exception):
            if pw:
                await pw.stop()
        logger.info(f"[Worker] Creator center session cleaned: {session_id}")
        return

    adapter = session.get("adapter")
    if adapter:
        await adapter.cleanup_session(session_id)


@app.post("/account/enrich")
async def enrich_account(req: EnrichAccountRequest):
    """
    使用 storage_state 重新打开平台页面，提取 user_id/name/avatar 等信息。
    用于“登录成功后信息补全”（DOM + Cookie），避免在 API 进程内运行 Playwright。
    """
    try:
        platform_code = (req.platform or "").lower()
        adapter_class = PLATFORM_ADAPTERS.get(platform_code)
        if not adapter_class:
            return JSONResponse(status_code=400, content={"success": False, "error": f"Unsupported platform: {req.platform}"})

        profile_url = _PLATFORM_PROFILE_URL.get(platform_code)
        if not profile_url:
            return JSONResponse(status_code=400, content={"success": False, "error": f"No profile url for platform: {req.platform}"})

        from utils.playwright_provider import async_playwright
        from myUtils.account_network import resolve_account_network
        from myUtils.playwright_context_factory import create_context_with_policy
        import inspect

        headless = req.headless if req.headless is not None else _env_bool("PLAYWRIGHT_HEADLESS", True)
        adapter = adapter_class(config={"headless": headless, "account_id": req.account_id})
        network = resolve_account_network(req.account_id, platform=platform_code)
        proxy = network.get("proxy")
        if req.proxy and req.proxy != proxy:
            logger.warning(
                f"[Worker] Ignoring caller-supplied proxy for account={req.account_id}; "
                "using the account-bound network policy"
            )

        pw = await async_playwright().start()
        browser = None
        context = None
        try:
            if platform_code in {"tiktok", "tk"}:
                chrome_executable = None
                for chrome_path in (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                ):
                    if chrome_path.is_file():
                        chrome_executable = str(chrome_path)
                        break
                launch_kwargs = {
                    "headless": headless,
                    "args": ["--no-sandbox", "--disable-quic", "--disable-http2"],
                }
                if chrome_executable:
                    launch_kwargs["executable_path"] = chrome_executable
                if proxy:
                    launch_kwargs["proxy"] = proxy
                else:
                    launch_kwargs["env"] = {
                        str(name): str(value)
                        for name, value in os.environ.items()
                        if str(name).lower() not in {"http_proxy", "https_proxy", "all_proxy"}
                    }
                    launch_kwargs["args"].extend(["--no-proxy-server", "--proxy-bypass-list=*"])
                browser = await pw.chromium.launch(**launch_kwargs)
                context = await browser.new_context(
                    storage_state=req.storage_state,
                    viewport={"width": 1280, "height": 800},
                    locale="en-US",
                )
            else:
                launch_kwargs = {"args": ["--no-sandbox"]}
                if proxy:
                    launch_kwargs["proxy"] = proxy
                browser, context, _, _ = await create_context_with_policy(
                    pw,
                    platform=platform_code,
                    account_id=req.account_id,
                    headless=headless,
                    storage_state=req.storage_state,
                    force_ephemeral=bool(req.storage_state),
                    disable_proxy=bool(network.get("disable_proxy", not proxy)) and not proxy,
                    ignore_policy_proxy=bool(proxy),
                    launch_kwargs=launch_kwargs,
                )

            page = await context.new_page()
            if platform_code in {"tiktok", "tk"}:
                attach_identity_listener = getattr(adapter, "_attach_identity_response_listener", None)
                if attach_identity_listener:
                    attach_identity_listener(page)
            await page.goto(profile_url, timeout=req.timeout_ms, wait_until="domcontentloaded")
            await asyncio.sleep(2)

            cookies_list = await context.cookies()

            user_info = None
            extract_fn = getattr(adapter, "_extract_user_info", None)
            if extract_fn:
                try:
                    sig = inspect.signature(extract_fn)
                    if len(sig.parameters) >= 4:
                        user_info = await extract_fn(page, cookies_list, req.storage_state)
                    else:
                        user_info = await extract_fn(page, cookies_list)
                except TypeError:
                    user_info = await extract_fn(page, cookies_list)
            else:
                user_info = None
            if not user_info:
                return {"success": True, "data": {"user_id": None, "name": None, "avatar": None, "extra": None}}

            return {
                "success": True,
                "data": {
                    "user_id": user_info.user_id,
                    "name": user_info.name,
                    "avatar": user_info.avatar,
                    "extra": user_info.extra,
                },
            }
        finally:
            with contextlib.suppress(Exception):
                if context:
                    await context.close()
            with contextlib.suppress(Exception):
                if browser:
                    await browser.close()
            with contextlib.suppress(Exception):
                await pw.stop()

    except Exception as e:
        err = str(e) or repr(e) or type(e).__name__
        logger.error(f"[Worker] enrich_account failed: {err}", exc_info=True)
        return JSONResponse(status_code=500, content={"success": False, "error": err})

@app.post("/qrcode/generate")
async def generate_qrcode(
    platform: str,
    account_id: str,
    headless: bool | None = None,
    proxy_json: str | None = None,
    proxy_data: dict[str, str] | None = Body(default=None),
):
    """
    生成登录二维码

    Args:
        platform: 平台名称 (tencent/douyin/kuaishou/xiaohongshu/bilibili/tiktok)
        account_id: 账号ID
        headless: 是否无头模式
    """
    try:
        logger.info(f"[Worker] Generate QR: platform={platform} account={account_id}")

        # 获取平台适配器
        adapter_class = PLATFORM_ADAPTERS.get(platform)
        if not adapter_class:
            return JSONResponse(
                status_code=400,
                content={"success": False, "error": f"Unsupported platform: {platform}"}
            )

        if headless is None:
            headless = _env_bool("PLAYWRIGHT_HEADLESS", True)
        if platform.lower() in {"douyin", "tiktok", "tk", "tencent", "channels", "kuaishou", "instagram"} and headless:
            logger.info(f"[Worker] Forcing visible browser for {platform} QR login")
            headless = False

        proxy = None
        if proxy_json or isinstance(proxy_data, dict):
            parsed_proxy = proxy_data if isinstance(proxy_data, dict) else json.loads(proxy_json)
            if not isinstance(parsed_proxy, dict) or not str(parsed_proxy.get("server") or "").strip():
                raise ValueError("登录代理配置无效")
            proxy = {
                "server": str(parsed_proxy["server"]).strip(),
                "username": str(parsed_proxy.get("username") or ""),
                "password": str(parsed_proxy.get("password") or ""),
            }

        # 创建适配器实例
        adapter = adapter_class(config={"headless": headless, "account_id": account_id, "proxy": proxy})

        # 生成二维码
        qr_data = await adapter.get_qrcode()

        # 存储会话信息
        async with sessions_lock:
            sessions[qr_data.session_id] = {
                "platform": platform,
                "account_id": account_id,
                "adapter": adapter,
                "qr_data": qr_data,
                "created_at": asyncio.get_running_loop().time(),
                "expires_in": int(qr_data.expires_in or 300),
            }

        logger.info(f"[Worker] QR generated: session={qr_data.session_id[:8]}")

        return {
            "success": True,
            "data": {
                "session_id": qr_data.session_id,
                "qr_url": qr_data.qr_url,
                "qr_image": qr_data.qr_image,
                "expires_in": qr_data.expires_in,
            }
        }

    except Exception as e:
        err = str(e) or type(e).__name__
        if isinstance(e, NotImplementedError) and sys.platform == "win32":
            err = (
                f"{err} (Windows asyncio subprocess 未启用；"
                f"policy={asyncio.get_event_loop_policy().__class__.__name__}；"
                "请使用 start_worker.bat 启动 Worker，勿用 reload)"
            )
        logger.error(f"[Worker] QR generation failed: {err}", exc_info=True)
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": err}
        )


@app.post("/douyin/music/list")
async def list_douyin_music(req: DouyinMusicListRequest):
    """Read the current account's music list from Douyin Creator Center.

    The request is executed inside the account's Playwright context so Douyin
    supplies the account cookies, browser headers and any current page tokens.
    This endpoint only reads music metadata; audio is intentionally not
    downloaded here and is fetched by the UI only when the user previews a song.
    """
    if not req.storage_state:
        return JSONResponse(status_code=400, content={"success": False, "error": "缺少抖音账号登录态"})

    source = str(req.source or "all").strip().lower()
    if source not in {"recommend", "rank", "fav", "all"}:
        return JSONResponse(status_code=400, content={"success": False, "error": "不支持的音乐分类"})

    from utils.playwright_provider import async_playwright
    from myUtils.account_network import resolve_account_network
    from myUtils.playwright_context_factory import create_context_with_policy

    network = resolve_account_network(req.account_id, platform="douyin")
    pw = browser = context = None
    try:
        pw = await async_playwright().start()
        launch_kwargs: Dict[str, Any] = {"args": ["--no-sandbox"]}
        if network.get("proxy"):
            launch_kwargs["proxy"] = network["proxy"]
        browser, context, _, _ = await create_context_with_policy(
            pw,
            platform="douyin",
            account_id=req.account_id,
            headless=True,
            storage_state=req.storage_state,
            force_ephemeral=True,
            disable_proxy=bool(network.get("disable_proxy", not network.get("proxy"))) and not network.get("proxy"),
            ignore_policy_proxy=bool(network.get("proxy")),
            enable_fingerprint_init_script=False,
            enable_stealth_init_script=False,
            launch_kwargs=launch_kwargs,
        )
        page = await context.new_page()
        from platforms.douyin.music import read_music_list

        data = await read_music_list(page, source, req.limit)
        return {"success": True, "data": data}
    except Exception as e:
        logger.error(f"[Worker] Douyin music list failed: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})
    finally:
        if context:
            with contextlib.suppress(Exception):
                await context.close()
        if browser:
            with contextlib.suppress(Exception):
                await browser.close()
        if pw:
            with contextlib.suppress(Exception):
                await pw.stop()


@asynccontextmanager
async def _open_tiktok_music_editor(req: TikTokMusicListRequest, image_paths: list[str], network: dict):
    from utils.playwright_provider import async_playwright
    from myUtils.playwright_context_factory import create_context_with_policy
    from platforms.tiktok.music import prepare_photo_editor

    pw = browser = context = None
    try:
        pw = await async_playwright().start()
        launch_kwargs: Dict[str, Any] = {"args": ["--no-sandbox"]}
        if network.get("proxy"):
            launch_kwargs["proxy"] = network["proxy"]
        browser, context, _, _ = await create_context_with_policy(
            pw,
            platform="tiktok",
            account_id=req.account_id,
            headless=True,
            storage_state=req.storage_state,
            force_ephemeral=True,
            disable_proxy=bool(network.get("disable_proxy", not network.get("proxy"))) and not network.get("proxy"),
            ignore_policy_proxy=bool(network.get("proxy")),
            enable_fingerprint_init_script=False,
            enable_stealth_init_script=False,
            launch_kwargs=launch_kwargs,
        )
        page = await context.new_page()
        await prepare_photo_editor(page, image_paths)
        yield page
    finally:
        if context:
            with contextlib.suppress(Exception):
                await context.close()
        if browser:
            with contextlib.suppress(Exception):
                await browser.close()
        if pw:
            with contextlib.suppress(Exception):
                await pw.stop()


@dataclass
class _TikTokMusicEditor:
    account_key: bytes
    photos: tuple[tuple[str, int, int], ...]
    page: Any
    resources: AsyncExitStack
    expires_at: float


_TIKTOK_MUSIC_EDITOR_IDLE_SECONDS = 180
_tiktok_music_editor: _TikTokMusicEditor | None = None
_tiktok_music_editor_lock = asyncio.Lock()


async def _close_tiktok_music_editor() -> None:
    global _tiktok_music_editor
    editor, _tiktok_music_editor = _tiktok_music_editor, None
    if editor is not None:
        closing = asyncio.create_task(editor.resources.aclose())
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            await closing
            raise


async def _read_tiktok_music(req: TikTokMusicListRequest, source: str, image_paths: list[str], network: dict):
    from myUtils.fingerprint_policy import get_fingerprint_policy
    from platforms.tiktok.music import close_music_picker, read_music_list

    global _tiktok_music_editor
    # Concurrent reads use separate pages so switching tabs cannot disrupt an ongoing read.
    if not req.account_id or _tiktok_music_editor_lock.locked():
        async with _open_tiktok_music_editor(req, image_paths, network) as page:
            return await read_music_list(page, source, req.limit), False

    policy = get_fingerprint_policy(req.account_id, "tiktok")
    settings = json.dumps([req.account_id, req.storage_state, network, policy], sort_keys=True)
    account_key = sha256(settings.encode()).digest()
    photo_metadata = []
    for path in image_paths:
        stat = Path(path).stat()
        photo_metadata.append((path, stat.st_mtime_ns, stat.st_size))
    photos = tuple(photo_metadata)
    loop = asyncio.get_running_loop()

    async with _tiktok_music_editor_lock:
        editor = _tiktok_music_editor
        if (
            editor is not None and editor.expires_at > loop.time() and editor.account_key == account_key
            and (not photos or editor.photos == photos) and not editor.page.is_closed()
        ):
            try:
                data = await read_music_list(editor.page, source, req.limit, fresh_response_timeout=8)
                reusable = await close_music_picker(editor.page)
            except asyncio.CancelledError:
                await _close_tiktok_music_editor()
                raise
            except Exception as exc:
                logger.info("[Worker] TikTok music editor refresh retry ({}).", type(exc).__name__)
            else:
                if reusable:
                    editor.expires_at = loop.time() + _TIKTOK_MUSIC_EDITOR_IDLE_SECONDS
                else:
                    await _close_tiktok_music_editor()
                return data, True

        await _close_tiktok_music_editor()
        async with AsyncExitStack() as resources:
            page = await resources.enter_async_context(_open_tiktok_music_editor(req, image_paths, network))
            data = await read_music_list(page, source, req.limit)
            if await close_music_picker(page):
                _tiktok_music_editor = _TikTokMusicEditor(
                    account_key, photos, page, resources.pop_all(), loop.time() + _TIKTOK_MUSIC_EDITOR_IDLE_SECONDS,
                )
            return data, False


@app.post("/tiktok/music/list")
async def list_tiktok_music(req: TikTokMusicListRequest):
    """Read the account's music in a temporary editor and reuse a ready editor briefly."""
    if not req.storage_state:
        return JSONResponse(status_code=400, content={"success": False, "error": "缺少 TikTok 账号登录态"})

    source = str(req.source or "all").strip().lower()
    if source not in {"recommend", "fav", "recent", "all"}:
        return JSONResponse(status_code=400, content={"success": False, "error": "不支持的 TikTok 音乐分类"})

    from myUtils.account_network import resolve_account_network
    from platforms.path_utils import resolve_video_file

    image_paths = []
    if source in {"all", "recommend"}:
        image_paths = [str(resolve_video_file(path)) for path in req.image_paths if str(path or "").strip()]
        if not image_paths:
            return JSONResponse(status_code=400, content={"success": False, "error": "缺少 TikTok 图文图片素材"})
        missing = [path for path in image_paths if not Path(path).is_file()]
        if missing:
            return JSONResponse(status_code=400, content={
                "success": False,
                "error": f"TikTok 图文图片文件不存在: {missing[:3]}",
            })

    clock = asyncio.get_running_loop()
    started = clock.time()
    try:
        network = resolve_account_network(req.account_id, platform="tiktok")
        data, reused = await _read_tiktok_music(req, source, image_paths, network)
        logger.info(
            "[Worker] TikTok music source={} editor_reused={} songs={} elapsed_ms={}",
            source, reused, data["total"], round((clock.time() - started) * 1000),
        )
        return {"success": True, "data": data}
    except Exception as exc:
        logger.error(f"[Worker] TikTok music list failed: {exc}", exc_info=True)
        return JSONResponse(status_code=500, content={"success": False, "error": "读取 TikTok 音乐失败，请查看服务日志"})


@app.get("/qrcode/status/{session_id}")
async def poll_qrcode_status(session_id: str):
    """
    轮询登录状态

    Args:
        session_id: 会话ID
    """
    try:
        # 检查会话是否存在
        async with sessions_lock:
            session = sessions.get(session_id)
        if not session:
            return JSONResponse(status_code=404, content={"success": False, "error": "Session not found or expired"})

        adapter = session["adapter"]

        # 轮询状态
        result = await adapter.poll_status(session_id)

        # 如果登录成功或失败，清理会话
        if result.status in (LoginStatus.CONFIRMED, LoginStatus.FAILED, LoginStatus.EXPIRED):
            try:
                await adapter.cleanup_session(session_id)
            finally:
                async with sessions_lock:
                    sessions.pop(session_id, None)
            logger.info(f"[Worker] Session cleaned: {session_id[:8]} status={result.status.value}")

        return {
            "success": True,
            "data": {
                "status": result.status.value,
                "message": result.message,
                "cookies": result.cookies,
                "user_info": {
                    "user_id": result.user_info.user_id if result.user_info else None,
                    "name": result.user_info.name if result.user_info else None,
                    "avatar": result.user_info.avatar if result.user_info else None,
                    "extra": result.user_info.extra if result.user_info else None,
                } if result.user_info else None,
                "full_state": result.full_state,
            }
        }

    except Exception as e:
        err = str(e) or type(e).__name__
        if isinstance(e, NotImplementedError) and sys.platform == "win32":
            err = (
                f"{err} (Windows asyncio subprocess 未启用；"
                f"policy={asyncio.get_event_loop_policy().__class__.__name__}；"
                "请使用 start_worker.bat 启动 Worker，勿用 reload)"
            )
        logger.error(f"[Worker] Poll status failed: {err}", exc_info=True)
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": err}
        )


@app.get("/qrcode/debug/{session_id}")
async def debug_qrcode_session(session_id: str):
    """Inspect an active QR login session without changing its state."""
    try:
        async with sessions_lock:
            session = sessions.get(session_id)
        if not session:
            return JSONResponse(status_code=404, content={"success": False, "error": "Session not found"})

        adapter = session.get("adapter")
        page = getattr(adapter, "page", None) or None
        if not page and hasattr(adapter, "platform_name") and adapter.platform_name == "douyin":
            try:
                from app_new.session_manager import douyin_session_manager

                platform_session = douyin_session_manager.get_session(session_id)
                if platform_session:
                    page = platform_session.get("page")
                    context = platform_session.get("context")
                else:
                    context = None
            except Exception:
                context = None
        elif not page and hasattr(adapter, "platform_name") and adapter.platform_name == "tiktok":
            try:
                from app_new.session_manager import tiktok_session_manager

                platform_session = tiktok_session_manager.get_session(session_id)
                if platform_session:
                    page = platform_session.get("page")
                    context = platform_session.get("context")
                else:
                    context = None
            except Exception:
                context = None
        else:
            context = getattr(page, "context", None) if page else None

        if not page:
            return {"success": True, "session": session_id, "has_page": False}

        cookies = []
        try:
            cookies = await context.cookies() if context else []
        except Exception:
            cookies = []
        cookie_names = sorted({str(c.get("name")) for c in cookies if isinstance(c, dict) and c.get("name")})

        body_text = ""
        try:
            body_text = (await page.inner_text("body", timeout=1000))[:1000]
        except Exception:
            body_text = ""

        try:
            title = await page.title()
        except Exception:
            title = ""

        markers = ["扫码", "扫描", "确认", "登录", "授权", "成功", "失败", "过期", "刷新"]
        return {
            "success": True,
            "session": session_id,
            "platform": session.get("platform"),
            "account_id": session.get("account_id"),
            "url": page.url,
            "title": title,
            "cookie_names": cookie_names,
            "auth_cookie_names": [name for name in cookie_names if name in {
                "sessionid", "sessionid_ss", "sid_guard", "sid_tt", "passport_auth_id",
                "passport_auth_id_ss", "uid_tt", "uid_tt_ss", "sso_uid_tt", "sso_uid_tt_ss", "n_mh",
            }],
            "body_markers": [marker for marker in markers if marker in body_text],
            "body_preview": body_text[:300],
        }

    except Exception as e:
        err = str(e) or type(e).__name__
        logger.error(f"[Worker] Debug QR session failed: {err}", exc_info=True)
        return JSONResponse(status_code=500, content={"success": False, "error": err})


@app.delete("/qrcode/cancel/{session_id}")
async def cancel_qrcode(session_id: str):
    """
    取消登录会话

    Args:
        session_id: 会话ID
    """
    try:
        async with sessions_lock:
            session = sessions.get(session_id)
        if not session:
            return JSONResponse(status_code=404, content={"success": False, "error": "Session not found"})

        await _cleanup_session(session_id, session)
        async with sessions_lock:
            sessions.pop(session_id, None)

        logger.info(f"[Worker] Session cancelled: {session_id[:8]}")

        return {"success": True, "message": "Session cancelled"}

    except Exception as e:
        err = str(e) or type(e).__name__
        if isinstance(e, NotImplementedError) and sys.platform == "win32":
            err = (
                f"{err} (Windows asyncio subprocess 未启用；"
                f"policy={asyncio.get_event_loop_policy().__class__.__name__}；"
                "请使用 start_worker.bat 启动 Worker，勿用 reload)"
            )
        logger.error(f"[Worker] Cancel session failed: {err}", exc_info=True)
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": err}
        )


@app.on_event("startup")
async def startup_event():
    """启动事件"""
    logger.info("=" * 60)
    logger.info("Playwright Worker Started")
    logger.info("=" * 60)
    logger.info(f"Event Loop Policy: {asyncio.get_event_loop_policy().__class__.__name__}")
    logger.info(f"Supported Platforms: {list(PLATFORM_ADAPTERS.keys())}")
    logger.info("=" * 60)

    async def _periodic_cleanup():
        while True:
            try:
                now = asyncio.get_running_loop().time()
                async with sessions_lock:
                    expired = [
                        (sid, s)
                        for sid, s in sessions.items()
                        if now - float(s.get("created_at", now)) > float(s.get("expires_in", 300))
                    ]
                for sid, s in expired:
                    try:
                        await _cleanup_session(sid, s)
                    except Exception as e:
                        logger.warning(f"[Worker] Periodic cleanup failed: {sid[:8]} {e}")
                    finally:
                        async with sessions_lock:
                            sessions.pop(sid, None)
                if not _tiktok_music_editor_lock.locked():
                    async with _tiktok_music_editor_lock:
                        if _tiktok_music_editor is not None and _tiktok_music_editor.expires_at <= now:
                            await _close_tiktok_music_editor()
                await asyncio.sleep(15)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[Worker] Periodic cleanup loop error: {e}")
                await asyncio.sleep(5)

    global _cleanup_task
    _cleanup_task = asyncio.create_task(_periodic_cleanup())


@app.on_event("shutdown")
async def shutdown_event():
    """关闭事件 - 清理所有会话"""
    logger.info("[Worker] Shutting down, cleaning up sessions...")

    global _cleanup_task
    if _cleanup_task:
        _cleanup_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _cleanup_task
        _cleanup_task = None

    async with _tiktok_music_editor_lock:
        await _close_tiktok_music_editor()

    async with sessions_lock:
        items = list(sessions.items())

    for session_id, session in items:
        try:
            await _cleanup_session(session_id, session)
        except Exception as e:
            logger.error(f"[Worker] Cleanup failed for {session_id[:8]}: {e}")

    async with sessions_lock:
        sessions.clear()
    logger.info("[Worker] All sessions cleaned")


if __name__ == "__main__":
    # 配置
    HOST = "127.0.0.1"
    PORT = 7001  # 使用不同的端口，避免与 API 服务冲突

    PORT = int(os.getenv("PLAYWRIGHT_WORKER_PORT", str(PORT)))
    logger.info(f"Starting Playwright Worker on http://{HOST}:{PORT}")

    # 启动服务（不使用 reload）
    uvicorn.run(
        app,
        host=HOST,
        port=PORT,
        log_level="info",
        loop="asyncio"  # 使用我们设置的事件循环策略
    )
