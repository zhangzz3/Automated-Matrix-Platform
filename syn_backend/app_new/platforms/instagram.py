"""Instagram sign-in through the official website in a visible browser."""

from __future__ import annotations

import asyncio
import re
import time
from contextlib import AsyncExitStack, suppress
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from myUtils.playwright_context_factory import create_context_with_policy
from utils.playwright_provider import async_playwright

from .base import LoginResult, LoginStatus, PlatformAdapter, QRCodeData, UserInfo


INSTAGRAM_HOME_URL = "https://www.instagram.com/"
INSTAGRAM_LOGIN_URL = f"{INSTAGRAM_HOME_URL}accounts/login/"
_INSTAGRAM_EDIT_PROFILE_URL = f"{INSTAGRAM_HOME_URL}accounts/edit/"
_INSTAGRAM_VIEWER_QUERY = "PolarisStoriesV3TrayContainerQuery"
_INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com"}
_PROFILE_LABEL = re.compile(r"^(Profile|个人主页|个人资料|個人檔案|プロフィール)(?:\s|$)", re.I)
_SECURITY_PATHS = ("/challenge", "/checkpoint", "/accounts/two_factor", "/accounts/suspended")
_VERIFICATION_INPUT = 'input[autocomplete="one-time-code"], input[name="verificationCode"], input[name="verification_code"]'


def instagram_session_user_id(cookies: list) -> str | None:
    """Read Instagram's account ID only from an authenticated site cookie jar."""
    has_session = False
    user_ids = set()
    now = time.time()
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        if str(cookie.get("domain") or "").lower().lstrip(".") not in _INSTAGRAM_HOSTS:
            continue
        name = cookie.get("name")
        value = str(cookie.get("value") or "").strip()
        expires = cookie.get("expires", -1)
        if not value or not isinstance(expires, (int, float)) or (expires != -1 and expires <= now):
            continue
        if name == "sessionid":
            has_session = True
        elif name == "ds_user_id":
            user_ids.add(value)
    if has_session and len(user_ids) == 1:
        user_id = next(iter(user_ids))
        if re.fullmatch(r"[1-9][0-9]{0,24}", user_id):
            return user_id
    return None


def _is_instagram_viewer_response(response) -> bool:
    url = urlsplit(response.url)
    if (
        url.scheme != "https" or url.hostname not in _INSTAGRAM_HOSTS
        or url.path != "/api/graphql" or response.request.method != "POST" or response.status != 200
    ):
        return False
    form = parse_qs(response.request.post_data or "")
    return form.get("fb_api_req_friendly_name") == [_INSTAGRAM_VIEWER_QUERY]


def _instagram_viewer_identity(payload, expected_uid: str) -> UserInfo | None:
    user = (payload.get("data") or {}).get("xdt_viewer", {}).get("user") or {}
    if str(user.get("id") or "") != expected_uid:
        return None
    username = user.get("username")
    avatar = user.get("profile_pic_url")
    if not isinstance(username, str) or not re.fullmatch(r"[a-zA-Z0-9_.]{1,30}", username):
        return None
    return UserInfo(
        user_id=expected_uid,
        name=f"@{username}",
        username=username,
        avatar=avatar if isinstance(avatar, str) and urlsplit(avatar).scheme == "https" else None,
    )


async def read_instagram_viewer_profile(context, expected_uid: str) -> UserInfo | None:
    """Read the signed-in viewer from a request initiated by Instagram's edit page."""
    page = await context.new_page()
    try:
        async with page.expect_response(_is_instagram_viewer_response, timeout=18000) as pending:
            await page.goto(_INSTAGRAM_EDIT_PROFILE_URL, wait_until="commit", timeout=14000)
        response = await pending.value
        url = urlsplit(page.url)
        if url.scheme != "https" or url.hostname not in _INSTAGRAM_HOSTS or url.path.rstrip("/") != "/accounts/edit":
            return None
        if instagram_session_user_id(await context.cookies(INSTAGRAM_HOME_URL)) != expected_uid:
            return None
        return _instagram_viewer_identity(await asyncio.wait_for(response.json(), timeout=5), expected_uid)
    finally:
        with suppress(Exception):
            await page.close()


async def inspect_instagram_session(page, context) -> tuple[str, UserInfo | None]:
    """Confirm the official site, the signed-in UI, and a stable account ID."""
    url = urlsplit(page.url)
    if url.scheme != "https" or url.hostname not in _INSTAGRAM_HOSTS:
        return "unconfirmed", None
    path = url.path.lower()
    if path.startswith(_SECURITY_PATHS) or await page.locator(_VERIFICATION_INPUT).first.is_visible():
        return "verification", None
    if path.startswith("/accounts/onetap"):
        return "unconfirmed", None
    if path.startswith("/accounts/login") or await page.locator('input[name="password"]').first.is_visible():
        return "login_required", None

    user_id = instagram_session_user_id(await context.cookies(INSTAGRAM_HOME_URL))
    if not user_id:
        return "login_required", None

    profile = page.get_by_role("link", name=_PROFILE_LABEL).first
    username = avatar = None
    if await profile.is_visible():
        href = await profile.get_attribute("href", timeout=1500)
        handle = urlsplit(href or "").path.strip("/")
        if re.fullmatch(r"[a-zA-Z0-9_.]{1,30}", handle):
            username = handle
        image = profile.locator("img").first
        if await image.count():
            src = await image.get_attribute("src", timeout=1500)
            if src and src.startswith("https://"):
                avatar = src
    elif not await page.locator('a[href="/direct/inbox/"]').first.is_visible():
        return "unconfirmed", None

    return "logged_in", UserInfo(
        user_id=user_id,
        name=f"@{username}" if username else None,
        username=username,
        avatar=avatar,
    )


class InstagramAdapter(PlatformAdapter):
    def __init__(self, config=None):
        super().__init__(config)
        self.platform_name = "instagram"
        self._session_id = None
        self._resources = None
        self._page = None
        self._context = None

    async def get_qrcode(self) -> QRCodeData:
        """Start the existing login session in browser mode."""
        session_id = str(uuid4())
        proxy = self.config.get("proxy")
        async with AsyncExitStack() as resources:
            playwright = await async_playwright().start()
            resources.push_async_callback(playwright.stop)
            browser, context, _, _ = await create_context_with_policy(
                playwright,
                platform=self.platform_name,
                account_id=self.config.get("account_id"),
                headless=False,
                force_ephemeral=True,
                disable_proxy=not bool(proxy),
                ignore_policy_proxy=True,
                enable_fingerprint_init_script=False,
                enable_stealth_init_script=False,
                launch_kwargs={"proxy": proxy} if proxy else {},
                base_context_opts={
                    "locale": "en-US",
                    "viewport": {"width": 1440, "height": 900},
                    "ignore_https_errors": False,
                },
            )
            if browser:
                resources.push_async_callback(browser.close)
            resources.push_async_callback(context.close)
            page = await context.new_page()
            response = await page.goto(INSTAGRAM_LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
            if response and response.status >= 400:
                raise RuntimeError(f"Instagram 登录页返回 HTTP {response.status}，请检查所选登录网络")
            self._session_id = session_id
            self._page = page
            self._context = context
            self._resources = resources.pop_all()

        return QRCodeData(session_id=session_id, qr_url=INSTAGRAM_LOGIN_URL, qr_image="", expires_in=600)

    async def poll_status(self, session_id: str) -> LoginResult:
        page, context = self._page, self._context
        if session_id != self._session_id or page is None or page.is_closed():
            return LoginResult(LoginStatus.EXPIRED, "Instagram 登录窗口已关闭或会话已过期")
        try:
            status, user_info = await inspect_instagram_session(page, context)
            if user_info is not None:
                with suppress(Exception):
                    profile = await read_instagram_viewer_profile(context, user_info.user_id)
                    if profile is not None:
                        profile.avatar = profile.avatar or user_info.avatar
                        user_info = profile
                full_state = await context.storage_state()
                if instagram_session_user_id(full_state.get("cookies", [])) == user_info.user_id:
                    return LoginResult(
                        LoginStatus.CONFIRMED, "Instagram 登录已确认", user_info=user_info, full_state=full_state,
                    )
        except Exception:
            # Navigation may replace the document between polls.
            if page.is_closed():
                return LoginResult(LoginStatus.EXPIRED, "Instagram 登录窗口已关闭")
        else:
            if status == "verification":
                return LoginResult(LoginStatus.WAITING, "请在 Instagram 浏览器窗口完成安全验证")
        return LoginResult(LoginStatus.WAITING, "请在 Instagram 浏览器窗口完成登录，直至进入主页")

    async def cleanup_session(self, session_id: str):
        if session_id != self._session_id:
            return
        resources, self._resources = self._resources, None
        self._session_id = self._page = self._context = None
        if resources:
            with suppress(Exception):
                await resources.aclose()
