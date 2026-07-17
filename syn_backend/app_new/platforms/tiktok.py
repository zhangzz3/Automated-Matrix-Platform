"""
TikTok Platform Adapter.

Uses the same browser-state login pattern as the other creator-center adapters.
TikTok changes its login DOM often, so QR extraction has a screenshot fallback.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import uuid
from typing import Any, Dict

from loguru import logger
from utils.playwright_provider import Page, async_playwright
from myUtils.playwright_context_factory import create_context_with_policy

from .base import LoginResult, LoginStatus, PlatformAdapter, QRCodeData, UserInfo
from ..session_manager import tiktok_session_manager


class TikTokAdapter(PlatformAdapter):
    """TikTok login adapter."""

    AUTH_COOKIE_NAMES = {
        "sessionid",
        "sessionid_ss",
        "sid_tt",
        "sid_guard",
        "uid_tt",
        "uid_tt_ss",
        "sso_uid_tt",
        "sso_uid_tt_ss",
        "sid_ucp_v1",
        "ssid_ucp_v1",
        "passport_auth_id",
        "passport_auth_id_ss",
        "multi_sids",
        "cmpl_token",
        "odin_tt",
    }

    LOGIN_URL = "https://www.tiktok.com/login?lang=en"
    STUDIO_URL = "https://www.tiktok.com/tiktokstudio/content"

    def __init__(self, config: Dict[str, Any] | None = None):
        super().__init__(config)
        self.platform_name = "tiktok"
        self.headless = config.get("headless", True) if config else True
        self.account_id = config.get("account_id") if config else None

    async def get_qrcode(self) -> QRCodeData:
        session_id = str(uuid.uuid4())
        try:
            playwright = await async_playwright().start()
            browser, context, _, _ = await create_context_with_policy(
                playwright,
                platform=self.platform_name,
                account_id=self.account_id,
                headless=self.headless,
                force_ephemeral=True,
                disable_proxy=False,
                base_context_opts={
                    "viewport": {"width": 1280, "height": 800},
                    "locale": "en-US",
                },
                launch_kwargs={
                    "args": [
                        "--no-sandbox",
                        "--disable-quic",
                        "--disable-http2",
                        "--disable-blink-features=AutomationControlled",
                    ]
                },
            )
            page = await context.new_page()

            tiktok_session_manager.create_session(
                session_id,
                {
                    "playwright": playwright,
                    "browser": browser,
                    "context": context,
                    "page": page,
                },
            )

            await page.goto(self.LOGIN_URL, timeout=60000, wait_until="domcontentloaded")
            await self._try_open_qr_login(page)
            await asyncio.sleep(2)

            qr_image = await self._extract_qr_image(page)
            if not qr_image:
                qr_image = await self._screenshot_data_url(page)

            logger.info(f"[TikTok] QR code prepared: session={session_id[:8]}")
            return QRCodeData(
                session_id=session_id,
                qr_url=self.LOGIN_URL,
                qr_image=qr_image,
                expires_in=300,
            )
        except Exception as e:
            await self.cleanup_session(session_id)
            logger.error(f"[TikTok] QR generation failed: {e}")
            raise

    async def poll_status(self, session_id: str) -> LoginResult:
        session = tiktok_session_manager.get_session(session_id)
        if not session:
            return LoginResult(status=LoginStatus.EXPIRED, message="Session expired")

        page = session["page"]
        context = session["context"]

        try:
            cookies_list = await context.cookies()
            cookies_dict = self._cookies_to_dict(cookies_list)
            auth_cookies = {
                k: v
                for k, v in cookies_dict.items()
                if k in self.AUTH_COOKIE_NAMES and v
            }

            current_url = (page.url or "").lower()
            on_login_page = self._is_login_url(current_url)

            if auth_cookies and on_login_page:
                with contextlib.suppress(Exception):
                    await page.goto(self.STUDIO_URL, timeout=20000, wait_until="domcontentloaded")
                    await asyncio.sleep(3)
                current_url = (page.url or "").lower()
                on_login_page = self._is_login_url(current_url)

            if auth_cookies and not on_login_page:
                full_state = await context.storage_state()
                user_info = await self._extract_user_info(page, cookies_list, full_state)
                if not user_info.user_id:
                    user_info.user_id = self._first_cookie_value(
                        cookies_list,
                        [
                            "uid_tt",
                            "uid_tt_ss",
                            "sso_uid_tt",
                            "sso_uid_tt_ss",
                            "sid_tt",
                            "sessionid",
                            "passport_auth_id",
                        ],
                    ) or self.account_id or session_id
                    if not user_info.name and not self._looks_like_token(user_info.user_id):
                        user_info.name = user_info.user_id

                await self.cleanup_session(session_id)
                logger.info(f"[TikTok] Login confirmed: uid={user_info.user_id}")
                return LoginResult(
                    status=LoginStatus.CONFIRMED,
                    message="Login successful",
                    cookies=cookies_dict,
                    user_info=user_info,
                    full_state=full_state,
                )

            if not auth_cookies:
                try:
                    text = await page.locator("body").inner_text(timeout=1000)
                    if "confirm" in text.lower() and ("phone" in text.lower() or "app" in text.lower()):
                        return LoginResult(status=LoginStatus.SCANNED, message="Scanned, confirm on phone")
                except Exception:
                    pass

            return LoginResult(status=LoginStatus.WAITING, message="Waiting for scan")
        except Exception as e:
            logger.error(f"[TikTok] Poll failed: {e}")
            return LoginResult(status=LoginStatus.FAILED, message=str(e))

    async def cleanup_session(self, session_id: str):
        session = tiktok_session_manager.remove_session(session_id)
        if not session:
            return
        try:
            context = session.get("context")
            if context:
                await context.close()
            browser = session.get("browser")
            if browser:
                await browser.close()
            playwright = session.get("playwright")
            if playwright:
                await playwright.stop()
        except Exception as e:
            logger.warning(f"[TikTok] Cleanup failed: {e}")

    async def supports_api_login(self) -> bool:
        return False

    @staticmethod
    def _is_login_url(url: str) -> bool:
        lower = (url or "").lower()
        return "/login" in lower or "login?" in lower or "login." in lower

    async def _try_open_qr_login(self, page: Page) -> None:
        channel_labels = [
            "Use QR code",
            "使用二维码登录",
            "二维码登录",
        ]
        for label in channel_labels:
            try:
                locator = page.locator("[data-e2e='channel-item']").filter(has_text=label).first
                if await locator.count():
                    await locator.click(timeout=5000)
                    await page.wait_for_url("**/login/qrcode**", timeout=10000)
                    return
            except Exception:
                continue

        labels = [
            "Use QR code",
            "QR code",
            "Log in with QR code",
            "Scan QR code",
            "使用二维码",
            "二维码",
        ]
        for label in labels:
            try:
                locator = page.get_by_text(label, exact=False).first
                if await locator.count():
                    await locator.click(timeout=3000)
                    with contextlib.suppress(Exception):
                        await page.wait_for_url("**/login/qrcode**", timeout=10000)
                    await asyncio.sleep(1)
                    return
            except Exception:
                continue

    async def _extract_qr_image(self, page: Page) -> str | None:
        selectors = [
            "img[alt='qrcode']",
            "img[alt*='qr' i]",
            "[data-e2e='qr-code'] img",
            "[data-e2e*='qr'] img",
            "img[src*='qrcode']",
            "img[src*='qr']",
            "[data-e2e='qr-code'] canvas",
            "[data-e2e*='qr'] canvas",
            "div[class*='QRCode'] canvas",
            "div[class*='qr'] canvas",
        ]
        for selector in selectors:
            try:
                element = await page.query_selector(selector)
                if not element:
                    continue
                if not await self._looks_like_qr_element(element):
                    continue
                png = await element.screenshot(type="png")
                if png:
                    return "data:image/png;base64," + base64.b64encode(png).decode("utf-8")
            except Exception:
                continue
        return None

    async def _screenshot_data_url(self, page: Page) -> str:
        element = await page.query_selector("[data-e2e='qr-code'] img")
        if not element or not await self._looks_like_qr_element(element):
            element = await page.query_selector("[data-e2e='qr-code']")
        if not element:
            element = await page.query_selector("#loginContainer")
        if not element:
            element = await page.query_selector("body")
        png = await (element.screenshot(type="png") if element else page.screenshot(full_page=False))
        return "data:image/png;base64," + base64.b64encode(png).decode("utf-8")

    async def _looks_like_qr_element(self, element: Any) -> bool:
        try:
            box = await element.bounding_box()
            if not box:
                return False
            width = float(box.get("width") or 0)
            height = float(box.get("height") or 0)
            if width < 120 or height < 120:
                return False
            if width > 500 or height > 500:
                return False
            ratio = width / height if height else 0
            return 0.75 <= ratio <= 1.35
        except Exception:
            return False

    async def _extract_user_info(self, page: Page, cookies_list: list, full_state: Dict[str, Any] | None = None) -> UserInfo:
        user_info = UserInfo()
        try:
            if "tiktokstudio" not in (page.url or ""):
                await page.goto(self.STUDIO_URL, timeout=20000, wait_until="domcontentloaded")
            await asyncio.sleep(8)
        except Exception as e:
            logger.warning(f"[TikTok] Navigate studio for user info failed: {e}")

        try:
            data = await page.evaluate(
                """() => {
                    const clean = (v) => (v || '').trim();
                    const parseHandle = (href) => {
                        const text = String(href || '');
                        const match = text.match(/tiktok\\.com\\/@([^/?#]+)/i) || text.match(/\\/@([^/?#]+)/i);
                        return match ? '@' + decodeURIComponent(match[1]) : '';
                    };
                    const selectors = [
                        '[data-e2e*="username"]',
                        '[data-e2e*="user-title"]',
                        '[data-tt*="User"]',
                        '[class*="UserName"]',
                        '[class*="username"]',
                        '[class*="nickname"]'
                    ];
                    let name = '';
                    for (const sel of selectors) {
                        const el = document.querySelector(sel);
                        const text = clean(el && el.textContent);
                        if (text && text.length <= 80) {
                            name = text.split('\\n')[0].trim();
                            break;
                        }
                    }
                    if (!name) {
                        for (const link of Array.from(document.links || [])) {
                            const handle = parseHandle(link.href || link.getAttribute('href'));
                            if (handle) {
                                name = handle;
                                break;
                            }
                        }
                    }
                    const img = document.querySelector(
                        'img[data-tt*="Avatar"], img[src*="avt"], img[src*="avatar"], img[alt*="avatar"], [class*="avatar"] img'
                    );
                    return {
                        name,
                        avatar: img ? img.src : '',
                        title: document.title || '',
                        href: location.href || ''
                    };
                }"""
            )
            if isinstance(data, dict):
                user_info.name = data.get("name") or ""
                user_info.avatar = data.get("avatar") or ""
        except Exception as e:
            logger.warning(f"[TikTok] DOM user extraction failed: {e}")

        user_info.user_id = self._first_cookie_value(
            cookies_list,
            [
                "uid_tt",
                "uid_tt_ss",
                "sso_uid_tt",
                "sso_uid_tt_ss",
                "sid_tt",
                "sessionid",
                "passport_auth_id",
            ],
        )
        if not user_info.name and user_info.user_id and not self._looks_like_token(user_info.user_id):
            user_info.name = user_info.user_id
        return user_info

    @staticmethod
    def _looks_like_token(value: str | None) -> bool:
        text = str(value or "").strip()
        if len(text) >= 40 and all(ch in "0123456789abcdefABCDEF" for ch in text):
            return True
        return len(text) >= 60 and " " not in text

    @staticmethod
    def _cookies_to_dict(cookies_list: list) -> Dict[str, str]:
        cookies: Dict[str, str] = {}
        for cookie in cookies_list or []:
            if isinstance(cookie, dict) and cookie.get("name") and cookie.get("value"):
                cookies[str(cookie["name"])] = str(cookie["value"])
        return cookies

    @staticmethod
    def _first_cookie_value(cookies_list: list, names: list[str]) -> str | None:
        wanted = set(names)
        for cookie in cookies_list or []:
            if isinstance(cookie, dict) and cookie.get("name") in wanted and cookie.get("value"):
                return str(cookie.get("value"))
        return None
