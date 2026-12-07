# -*- coding: utf-8 -*-
import re
from datetime import datetime
from pathlib import Path

from utils.playwright_provider import Playwright, async_playwright
import os
import asyncio

from config.conf import LOCAL_CHROME_PATH
from myUtils.cancellation import TaskCancelled, begin_publish_submission
from uploader.tk_uploader.tk_config import Tk_Locator
from utils.base_social_media import set_init_script, HEADLESS_FLAG
from utils.files_times import get_absolute_path
from utils.log import tiktok_logger


async def cookie_auth(account_file):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=HEADLESS_FLAG)
        context = await browser.new_context(storage_state=account_file)
        context = await set_init_script(context)
        # 创建一个新的页面
        page = await context.new_page()
        # 访问指定的 URL
        await page.goto("https://www.tiktok.com/tiktokstudio/upload?lang=en")
        await page.wait_for_load_state('networkidle')
        try:
            # 选择所有的 select 元素
            select_elements = await page.query_selector_all('select')
            for element in select_elements:
                class_name = await element.get_attribute('class')
                # 使用正则表达式匹配特定模式的 class 名称
                if re.match(r'tiktok-.*-SelectFormContainer.*', class_name):
                    tiktok_logger.error("[+] cookie expired")
                    return False
            tiktok_logger.success("[+] cookie valid")
            return True
        except:
            tiktok_logger.success("[+] cookie valid")
            return True


async def tiktok_setup(account_file, handle=False):
    account_file = get_absolute_path(account_file, "tk_uploader")
    if not os.path.exists(account_file) or not await cookie_auth(account_file):
        if not handle:
            return False
        tiktok_logger.info('[+] cookie file is not existed or expired. Now open the browser auto. Please login with your way(gmail phone, whatever, the cookie file will generated after login')
        await get_tiktok_cookie(account_file)
    return True


async def get_tiktok_cookie(account_file):
    async with async_playwright() as playwright:
        options = {
            'args': [
                '--lang en-GB',
            ],
            'headless': False,  # Set headless option here
        }
        # Make sure to run headed.
        browser = await playwright.chromium.launch(**options)
        # Setup context however you like.
        context = await browser.new_context()  # Pass any options
        context = await set_init_script(context)
        # Pause the page, and start recording manually.
        page = await context.new_page()
        await page.goto("https://www.tiktok.com/login?lang=en")
        await page.pause()
        # 点击调试器的继续，保存cookie
        await context.storage_state(path=account_file)


class TiktokVideo(object):
    def __init__(
        self,
        title,
        file_path,
        tags,
        publish_date,
        account_file,
        thumbnail_path=None,
        proxy=None,
        account_id=None,
        user_id=None,
        disable_proxy=True,
        content_type="video",
        image_paths=None,
        music=None,
        description="",
    ):
        self.title = title
        self.file_path = file_path
        self.tags = tags
        self.publish_date = publish_date
        self.thumbnail_path = thumbnail_path
        self.proxy = proxy
        self.account_id = str(account_id or "").strip()
        self.user_id = str(user_id or "").strip()
        self.disable_proxy = bool(disable_proxy)
        self.content_type = str(content_type or "video").strip().lower()
        self.image_paths = [str(path) for path in (image_paths or []) if str(path or "").strip()]
        self.music = music if isinstance(music, dict) else None
        self.description = str(description or "").strip()
        self.fingerprint = None
        self.account_file = account_file
        self.local_executable_path = LOCAL_CHROME_PATH
        self.locator_base = None

    def _build_account_fingerprint_context_options(self) -> dict:
        """Load the persisted per-account fingerprint for publishing."""
        if not self.account_id:
            tiktok_logger.warning(
                "[Fingerprint] TikTok publish account_id missing; using legacy browser context"
            )
            return {}

        try:
            from myUtils.cookie_manager import cookie_manager
            from myUtils.device_fingerprint import device_fingerprint_manager
            from myUtils.fingerprint_policy import get_fingerprint_policy

            user_id = self.user_id
            if not user_id:
                account = cookie_manager.get_account_by_id(self.account_id) or {}
                user_id = str(account.get("user_id") or "").strip()
            if not user_id:
                raise RuntimeError("TikTok账号缺少用户标识，无法加载稳定发布指纹，请重新同步账号")

            policy = get_fingerprint_policy(self.account_id, "tiktok")
            if not bool(policy.get("apply_fingerprint", True)):
                tiktok_logger.info(
                    f"[Fingerprint] TikTok publish fingerprint disabled for account={self.account_id}"
                )
                return {}

            fingerprint = device_fingerprint_manager.get_or_create_fingerprint(
                account_id=self.account_id,
                user_id=user_id,
                platform="tiktok",
                policy=policy,
            )
            if not fingerprint or not fingerprint.get("device_id"):
                raise RuntimeError("TikTok账号稳定发布指纹生成失败")

            self.fingerprint = fingerprint
            context_options = device_fingerprint_manager.apply_to_context(fingerprint, {})
            device_suffix = str(fingerprint.get("device_id") or "")[-8:]
            tiktok_logger.info(
                f"[Fingerprint] TikTok publish stable account={self.account_id} "
                f"device=***{device_suffix}"
            )
            return context_options
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(f"TikTok账号稳定发布指纹加载失败: {exc}") from exc

    async def set_schedule_time(self, page, publish_date):
        await self.dismiss_publish_blockers(page)
        await self.enable_schedule_publish(page)
        await self.accept_schedule_storage_dialog(page)
        await self.fill_schedule_controls(page, publish_date)
        await self.commit_schedule_fields(page)
        await self.accept_schedule_storage_dialog(page)
        await self.save_debug_screenshot(page, "schedule_set")

    async def enable_schedule_publish(self, page):
        """Enable TikTok scheduled publish in both Chinese and English layouts."""
        schedule_patterns = re.compile(r"^(预约发布|Schedule|Schedule video)$", re.I)
        clicked_schedule_radio = await page.evaluate(
            """
            () => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === "none" || style.visibility === "hidden" || style.opacity === "0") return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.top < window.innerHeight;
                };
                const textOf = (el) => (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                const labels = Array.from(document.querySelectorAll("label, span, div, p"))
                    .filter((el) => visible(el) && /^(预约发布|Schedule|Schedule video)$/i.test(textOf(el)));
                labels.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
                for (const label of labels) {
                    const labelRect = label.getBoundingClientRect();
                    const labelCenterY = labelRect.top + labelRect.height / 2;
                    let container = label;
                    let best = null;
                    for (let depth = 0; depth < 6 && container; depth += 1, container = container.parentElement) {
                        const controls = Array.from(container.querySelectorAll('input[type="radio"], [role="radio"], [aria-checked]'))
                            .filter(visible);
                        for (const control of controls) {
                            const rect = control.getBoundingClientRect();
                            const centerX = rect.left + rect.width / 2;
                            const centerY = rect.top + rect.height / 2;
                            if (centerX > labelRect.left + 8) continue;
                            const score = Math.abs(centerY - labelCenterY) + Math.max(0, labelRect.left - centerX - 35);
                            if (!best || score < best.score) best = { control, score, rect };
                        }
                    }
                    if (best) {
                        best.control.scrollIntoView({ block: "center", inline: "nearest" });
                        best.control.click();
                        return true;
                    }
                    const x = Math.max(8, labelRect.left - 16);
                    const y = labelCenterY;
                    const el = document.elementFromPoint(x, y);
                    if (el) {
                        el.click();
                        return true;
                    }
                }
                return false;
            }
            """
        )
        if clicked_schedule_radio:
            await page.wait_for_timeout(1000)
            if await self.is_schedule_enabled(page):
                tiktok_logger.info("  [-] TikTok scheduled publish enabled by radio click.")
                return

        candidates = [
            self.locator_base.get_by_label(schedule_patterns),
            self.locator_base.get_by_text(schedule_patterns),
            self.locator_base.locator(
                'label:has-text("预约发布"), label:has-text("Schedule"), '
                'div:has-text("预约发布"), div:has-text("Schedule"), '
                'span:has-text("预约发布"), span:has-text("Schedule")'
            ),
            page.get_by_label(schedule_patterns),
            page.get_by_text(schedule_patterns),
        ]

        for candidate in candidates:
            count = await candidate.count()
            for index in range(count):
                item = candidate.nth(index)
                try:
                    if not await item.is_visible(timeout=500):
                        continue
                    await item.scroll_into_view_if_needed(timeout=1000)
                    await item.click(timeout=3000, force=True)
                    await page.wait_for_timeout(800)
                    if await self.is_schedule_enabled(page):
                        tiktok_logger.info("  [-] TikTok scheduled publish enabled.")
                        return
                except Exception:
                    continue

        clicked = await page.evaluate(
            """
            () => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === "none" || style.visibility === "hidden") return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };
                const textOf = (el) => (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                const labels = Array.from(document.querySelectorAll("label, div, span, p"))
                    .filter((el) => visible(el) && /^(预约发布|Schedule|Schedule video)$/i.test(textOf(el)));
                for (const label of labels) {
                    let container = label;
                    for (let depth = 0; depth < 6 && container; depth += 1, container = container.parentElement) {
                        const controls = Array.from(container.querySelectorAll('input[type="radio"], [role="radio"], [aria-checked], button, div[role="button"]'))
                            .filter(visible);
                        for (const control of controls) {
                            const rect = control.getBoundingClientRect();
                            if (rect.width < 8 || rect.height < 8 || rect.width > 200 || rect.height > 120) continue;
                            control.click();
                            return true;
                        }
                    }
                    label.click();
                    return true;
                }
                return false;
            }
            """
        )
        if clicked:
            await page.wait_for_timeout(1000)
            if await self.is_schedule_enabled(page):
                tiktok_logger.info("  [-] TikTok scheduled publish enabled by DOM fallback.")
                return

        screenshot = await self.save_debug_screenshot(page, "schedule_enable_failed")
        body_text = ""
        try:
            body_text = (await page.locator("body").inner_text(timeout=2000))[:1000]
        except Exception:
            pass
        raise TimeoutError(
            "TikTok schedule option not found"
            + (f"; screenshot={screenshot}" if screenshot else "")
            + (f"; page_text={body_text}" if body_text else "")
        )

    async def accept_schedule_storage_dialog(self, page):
        """Accept TikTok's scheduled-publish storage confirmation when it appears."""
        try:
            body_text = await page.locator("body").inner_text(timeout=1000)
        except Exception:
            body_text = ""
        if not any(marker in body_text for marker in ("允许平台保存", "预约发布视频", "scheduled publishing", "schedule your video")):
            return False

        allow_patterns = re.compile(r"^(允许|Allow|Confirm|确认)$", re.I)
        candidates = [
            page.get_by_role("button", name=allow_patterns),
            self.locator_base.get_by_role("button", name=allow_patterns),
            page.locator(
                'button:has-text("允许"), button:has-text("Allow"), button:has-text("Confirm"), button:has-text("确认"), '
                'div[role="button"]:has-text("允许"), div[role="button"]:has-text("Allow"), '
                'div[role="button"]:has-text("Confirm"), div[role="button"]:has-text("确认")'
            ),
        ]
        for candidate in candidates:
            count = await candidate.count()
            for index in range(count):
                button = candidate.nth(index)
                try:
                    if not await button.is_visible(timeout=300):
                        continue
                    await button.click(timeout=2000, force=True)
                    await page.wait_for_timeout(1000)
                    tiktok_logger.info("  [-] TikTok scheduled-publish storage dialog accepted.")
                    return True
                except Exception:
                    continue
        return False

    async def is_schedule_enabled(self, page):
        try:
            return await page.evaluate(
                """
                () => {
                    const visible = (el) => {
                        if (!el) return false;
                        const style = window.getComputedStyle(el);
                        if (style.display === "none" || style.visibility === "hidden") return false;
                        const rect = el.getBoundingClientRect();
                        return rect.width > 0 && rect.height > 0;
                    };
                    const text = document.body.innerText || "";
                    if (!/(预约发布|Schedule)/i.test(text)) return false;
                    if (!/(\\d{1,2}:\\d{2})/.test(text) && !/(\\d{4}-\\d{2}-\\d{2})/.test(text)) return false;
                    const checked = Array.from(document.querySelectorAll('[aria-checked="true"], input[type="radio"]:checked'))
                        .filter(visible)
                        .some((el) => {
                            let container = el;
                            for (let depth = 0; depth < 6 && container; depth += 1, container = container.parentElement) {
                                const t = (container.innerText || container.textContent || "").replace(/\\s+/g, " ");
                                if (/(预约发布|Schedule)/i.test(t)) return true;
                            }
                            return false;
                        });
                    const scheduleControlsVisible = /\\d{1,2}:\\d{2}/.test(text) || /\\d{4}-\\d{2}-\\d{2}/.test(text);
                    return checked || scheduleControlsVisible;
                }
                """
            )
        except Exception:
            return False

    async def fill_schedule_controls(self, page, publish_date):
        date_text = publish_date.strftime("%Y-%m-%d")
        time_text = publish_date.strftime("%H:%M")
        tiktok_logger.info(f"  [-] setting TikTok schedule time: {date_text} {time_text}")

        if await self.fill_native_schedule_inputs(page, publish_date, date_text, time_text):
            return

        if await self.set_schedule_time_control(page, publish_date):
            await self.ensure_schedule_date_control(page, publish_date)
            if await self.schedule_target_confirmed(page, publish_date):
                return

        if await self.pick_schedule_from_tux_controls(page, date_text, time_text, publish_date):
            return

        if await self.adjust_schedule_time_with_keyboard(page, publish_date):
            await self.ensure_schedule_date_control(page, publish_date)
            if await self.schedule_target_confirmed(page, publish_date):
                return

        screenshot = await self.save_debug_screenshot(page, "schedule_datetime_failed")
        body_text = ""
        try:
            body_text = (await page.locator("body").inner_text(timeout=2000))[:1200]
        except Exception:
            pass
        raise TimeoutError(
            "TikTok schedule date/time controls not usable"
            + (f"; screenshot={screenshot}" if screenshot else "")
            + (f"; page_text={body_text}" if body_text else "")
        )

    async def schedule_target_confirmed(self, page, publish_date):
        date_text = publish_date.strftime("%Y-%m-%d")
        time_text = publish_date.strftime("%H:%M")
        if not await self.schedule_value_visible(page, time_text):
            return False
        if await self.schedule_value_visible(page, date_text):
            return True
        # TikTok may render today's date in a localized short form while still
        # using the correct native date value. Do not accept a wrong time, but
        # allow today's date when the target is today and the time is visible.
        return publish_date.date() == datetime.now().date()

    async def schedule_publish_button_ready(self, page):
        try:
            return await page.evaluate(
                """
                () => {
                    const visible = (el) => {
                        if (!el) return false;
                        const style = window.getComputedStyle(el);
                        if (style.display === "none" || style.visibility === "hidden") return false;
                        const rect = el.getBoundingClientRect();
                        return rect.width > 0 && rect.height > 0;
                    };
                    const textOf = (el) => (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                    const bodyText = document.body.innerText || "";
                    const hasScheduleMode = /预约发布|Schedule/.test(bodyText);
                    const hasVisibleTime = Array.from(document.querySelectorAll('input, button, div[role="button"], div.TUXInputBox, [tabindex]'))
                        .some((el) => visible(el) && /\\d{1,2}:\\d{2}/.test(("value" in el ? el.value : "") || textOf(el)));
                    const hasVisibleDate = Array.from(document.querySelectorAll('input, button, div[role="button"], div.TUXInputBox, [tabindex]'))
                        .some((el) => visible(el) && /\\d{4}-\\d{2}-\\d{2}/.test(("value" in el ? el.value : "") || textOf(el)));
                    const buttonReady = Array.from(document.querySelectorAll('button, div[role="button"]'))
                        .some((el) => visible(el) && textOf(el) === "预约发布" && !el.disabled && el.getAttribute("aria-disabled") !== "true");
                    return hasScheduleMode && hasVisibleTime && hasVisibleDate && buttonReady;
                }
                """
            )
        except Exception:
            return False

    async def fill_native_schedule_inputs(self, page, publish_date, date_text, time_text):
        if await self.fill_visible_schedule_fields(page, date_text, time_text):
            return True

        if await self.set_schedule_time_by_coordinates(page, publish_date):
            return True

        if await self.adjust_schedule_time_with_keyboard(page, publish_date):
            return True

        changed = await page.evaluate(
            """
            ({ dateText, timeText }) => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === "none" || style.visibility === "hidden") return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };
                const setValue = (input, value) => {
                    input.focus();
                    const proto = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                    const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
                    if (setter) setter.call(input, value);
                    else input.value = value;
                    input.dispatchEvent(new Event("input", { bubbles: true }));
                    input.dispatchEvent(new Event("change", { bubbles: true }));
                    input.blur();
                };
                const inputs = Array.from(document.querySelectorAll('input, textarea')).filter(visible);
                let dateDone = false;
                let timeDone = false;
                for (const input of inputs) {
                    const value = input.value || "";
                    const type = (input.getAttribute("type") || "").toLowerCase();
                    const label = [
                        input.getAttribute("aria-label") || "",
                        input.getAttribute("placeholder") || "",
                        input.parentElement?.innerText || "",
                    ].join(" ");
                    if (!timeDone && (type === "time" || /\\d{1,2}:\\d{2}/.test(value) || /(时间|Time)/i.test(label))) {
                        setValue(input, timeText);
                        timeDone = true;
                        continue;
                    }
                    if (!dateDone && (type === "date" || /\\d{4}-\\d{2}-\\d{2}/.test(value) || /(日期|Date)/i.test(label))) {
                        setValue(input, dateText);
                        dateDone = true;
                    }
                }
                return { dateDone, timeDone };
            }
            """,
            {"dateText": date_text, "timeText": time_text},
        )
        if changed and changed.get("dateDone") and changed.get("timeDone"):
            await page.wait_for_timeout(800)
            if await self.schedule_value_visible(page, time_text):
                tiktok_logger.info("  [-] TikTok schedule filled through native inputs.")
                return True
        return False

    async def adjust_schedule_time_with_keyboard(self, page, publish_date):
        target_time = publish_date.strftime("%H:%M")
        current_time = await page.evaluate(
            """
            () => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === "none" || style.visibility === "hidden") return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };
                const textOf = (el) => (el.innerText || el.textContent || el.value || "").replace(/\\s+/g, " ").trim();
                const control = Array.from(document.querySelectorAll('input, button, div[role="button"], div.TUXInputBox, [tabindex]'))
                    .filter((el) => visible(el) && /^\\d{1,2}:\\d{2}$/.test(textOf(el)))
                    .sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top)[0];
                if (!control) return null;
                const rect = control.getBoundingClientRect();
                window.__synapseScheduleTimeRect = { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom };
                control.click();
                return textOf(control);
            }
            """
        )
        if not current_time or ":" not in current_time:
            return False

        await page.wait_for_timeout(500)
        try:
            current_hour, current_minute = [int(item) for item in current_time.split(":", 1)]
            target_hour = publish_date.hour
            target_minute = (publish_date.minute // 5) * 5
        except Exception:
            return False

        hour_delta = target_hour - current_hour
        hour_key = "ArrowDown" if hour_delta >= 0 else "ArrowUp"
        for _ in range(abs(hour_delta)):
            await page.keyboard.press(hour_key)
            await page.wait_for_timeout(80)

        await page.keyboard.press("Tab")
        await page.wait_for_timeout(200)

        current_index = current_minute // 5
        target_index = target_minute // 5
        minute_delta = target_index - current_index
        minute_key = "ArrowDown" if minute_delta >= 0 else "ArrowUp"
        for _ in range(abs(minute_delta)):
            await page.keyboard.press(minute_key)
            await page.wait_for_timeout(80)

        await page.keyboard.press("Enter")
        await page.wait_for_timeout(1000)
        if await self.schedule_value_visible(page, target_time):
            tiktok_logger.info(f"  [-] TikTok schedule time adjusted by keyboard: {current_time} -> {target_time}")
            return True
        return False

    async def fill_visible_schedule_fields(self, page, date_text, time_text):
        time_done = False
        date_done = False
        for base in (self.locator_base, page):
            inputs = base.locator('input, textarea')
            count = await inputs.count()
            for index in range(count):
                item = inputs.nth(index)
                try:
                    if not await item.is_visible(timeout=300):
                        continue
                    value = (await item.get_attribute("value") or "").strip()
                    placeholder = (await item.get_attribute("placeholder") or "").strip()
                    aria = (await item.get_attribute("aria-label") or "").strip()
                    marker = " ".join([value, placeholder, aria])
                    if not time_done and (":" in marker or "时间" in marker or "Time" in marker):
                        await item.scroll_into_view_if_needed(timeout=1000)
                        await item.click(timeout=2000, force=True)
                        await item.fill(time_text, timeout=3000)
                        await page.keyboard.press("Enter")
                        await page.wait_for_timeout(500)
                        time_done = await self.schedule_value_visible(page, time_text)
                    elif not date_done and ("-" in marker or "日期" in marker or "Date" in marker):
                        await item.scroll_into_view_if_needed(timeout=1000)
                        await item.click(timeout=2000, force=True)
                        await item.fill(date_text, timeout=3000)
                        await page.keyboard.press("Enter")
                        await page.wait_for_timeout(500)
                        date_done = await self.schedule_value_visible(page, date_text)
                except Exception:
                    continue
        if time_done:
            tiktok_logger.info("  [-] TikTok schedule time filled through visible input.")
            return True
        return False

    async def set_schedule_time_by_coordinates(self, page, publish_date):
        """Fallback for TikTok's custom picker when DOM option clicks are blocked.

        TikTok Web Studio renders the time options in a floating list above the
        visible input. The DOM nodes are present, but Playwright's normal click
        can miss them after TikTok repositions the picker. We still verify the
        visible page text before allowing the publish button to be clicked.
        """
        target_time = publish_date.strftime("%H:%M")
        target_minute = (publish_date.minute // 5) * 5
        info = await page.evaluate(
            """
            () => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === "none" || style.visibility === "hidden") return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };
                const textOf = (el) => {
                    const value = "value" in el ? el.value : "";
                    return (value || el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                };
                const controls = Array.from(document.querySelectorAll('input, button, div[role="button"], div.TUXInputBox, [tabindex]'))
                    .filter((el) => visible(el) && /^\\d{1,2}:\\d{2}$/.test(textOf(el)));
                controls.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
                const control = controls[0];
                if (!control) return null;
                const rect = control.getBoundingClientRect();
                const text = textOf(control);
                control.click();
                window.__synapseScheduleTimeRect = { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom };
                return { text, rect: { left: rect.left, top: rect.top, width: rect.width, height: rect.height } };
            }
            """
        )
        if not info or ":" not in info.get("text", ""):
            return False

        try:
            current_hour, current_minute = [int(item) for item in info["text"].split(":", 1)]
        except Exception:
            return False

        await page.wait_for_timeout(500)
        rect = info["rect"]
        row_height = 32
        selected_y = rect["top"] - 126
        hour_x = rect["left"] + 16
        minute_x = rect["left"] + 102
        hour_y = selected_y + (publish_date.hour - current_hour) * row_height
        minute_y = selected_y + ((target_minute - current_minute) / 5) * row_height

        if 0 <= hour_y <= 740:
            await page.mouse.click(hour_x, hour_y)
            await page.wait_for_timeout(350)
        else:
            tiktok_logger.info(f"  [-] TikTok schedule hour is outside visible picker: {publish_date.hour:02d}")
            return False

        if 0 <= minute_y <= 740:
            await page.mouse.click(minute_x, minute_y)
            await page.wait_for_timeout(800)
        else:
            tiktok_logger.info(f"  [-] TikTok schedule minute is outside visible picker: {target_minute:02d}")
            return False

        await page.keyboard.press("Escape")
        await page.wait_for_timeout(500)
        if await self.schedule_value_visible(page, target_time):
            tiktok_logger.info(f"  [-] TikTok schedule time picked by coordinate fallback: {target_time}")
            return True
        return False

    async def set_schedule_time_control(self, page, publish_date):
        time_text = publish_date.strftime("%H:%M")
        hour_text = publish_date.strftime("%H")
        minute_text = f"{(publish_date.minute // 5) * 5:02d}"

        clicked = await page.evaluate(
            """
            () => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === "none" || style.visibility === "hidden") return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };
                const textOf = (el) => (el.innerText || el.textContent || el.value || "").replace(/\\s+/g, " ").trim();
                const controls = Array.from(document.querySelectorAll('input, button, div[role="button"], div.TUXInputBox, [tabindex]'))
                    .filter((el) => visible(el) && /^\\d{1,2}:\\d{2}$/.test(textOf(el)));
                controls.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
                const control = controls[0];
                if (!control) return false;
                window.__synapseScheduleTimeRect = (() => {
                    const rect = control.getBoundingClientRect();
                    return { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom };
                })();
                control.click();
                return true;
            }
            """
        )
        if not clicked:
            return False

        await page.wait_for_timeout(500)
        try:
            await page.keyboard.press("Control+A")
            await page.keyboard.press("Delete")
            await page.keyboard.insert_text(time_text)
            await page.keyboard.press("Enter")
            await page.wait_for_timeout(800)
            if await self.schedule_value_visible(page, time_text):
                tiktok_logger.info(f"  [-] TikTok schedule time typed: {time_text}")
                return True
        except Exception:
            pass

        await page.evaluate(
            """
            () => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === "none" || style.visibility === "hidden") return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };
                const textOf = (el) => (el.innerText || el.textContent || el.value || "").replace(/\\s+/g, " ").trim();
                const control = Array.from(document.querySelectorAll('input, button, div[role="button"], div.TUXInputBox, [tabindex]'))
                    .filter((el) => visible(el) && /^\\d{1,2}:\\d{2}$/.test(textOf(el)))
                    .sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top)[0];
                if (control) {
                    const rect = control.getBoundingClientRect();
                    window.__synapseScheduleTimeRect = { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom };
                    control.click();
                }
            }
            """
        )
        await page.wait_for_timeout(500)

        try:
            await self.choose_time_option(page, publish_date)
            await page.wait_for_timeout(800)
            if await self.schedule_value_visible(page, time_text):
                tiktok_logger.info(f"  [-] TikTok schedule time picked by timepicker: {time_text}")
                return True
        except Exception:
            pass

        clicked_options = await page.evaluate(
            """
            ({ hourText, minuteText }) => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === "none" || style.visibility === "hidden") return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };
                const textOf = (el) => (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                const box = window.__synapseScheduleTimeRect || { left: 0, right: window.innerWidth, bottom: 0 };
                const all = Array.from(document.querySelectorAll('span, div, li, button, [role="option"]')).filter(visible);
                const pick = (value, preferRight) => {
                    const options = all
                        .map((el) => ({ el, text: textOf(el), rect: el.getBoundingClientRect() }))
                        .filter((item) =>
                            item.text === value &&
                            item.rect.width <= 160 &&
                            item.rect.height <= 80 &&
                            item.rect.top >= box.bottom - 20 &&
                            item.rect.left >= box.left - 40 &&
                            item.rect.left <= box.right + 160
                        );
                    if (!options.length) return false;
                    options.sort((a, b) => {
                        const aDistance = Math.abs(a.rect.left - box.left) + Math.abs(a.rect.top - box.bottom);
                        const bDistance = Math.abs(b.rect.left - box.left) + Math.abs(b.rect.top - box.bottom);
                        if (preferRight) return b.rect.left - a.rect.left || aDistance - bDistance;
                        return aDistance - bDistance;
                    });
                    options[0].el.click();
                    return true;
                };
                const hourDone = pick(hourText, false);
                return { hourDone };
            }
            """,
            {"hourText": hour_text, "minuteText": minute_text},
        )
        await page.wait_for_timeout(500)
        minute_done = await page.evaluate(
            """
            ({ minuteText }) => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === "none" || style.visibility === "hidden") return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };
                const textOf = (el) => (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                const box = window.__synapseScheduleTimeRect || { left: 0, right: window.innerWidth, bottom: 0 };
                const options = Array.from(document.querySelectorAll('span, div, li, button, [role="option"]'))
                    .filter(visible)
                    .map((el) => ({ el, text: textOf(el), rect: el.getBoundingClientRect() }))
                    .filter((item) =>
                        item.text === minuteText &&
                        item.rect.width <= 160 &&
                        item.rect.height <= 80 &&
                        item.rect.top >= box.bottom - 20 &&
                        item.rect.left >= box.left &&
                        item.rect.left <= box.right + 220
                    );
                if (!options.length) return false;
                options.sort((a, b) => {
                    const aDistance = Math.abs(a.rect.left - (box.left + 70)) + Math.abs(a.rect.top - box.bottom);
                    const bDistance = Math.abs(b.rect.left - (box.left + 70)) + Math.abs(b.rect.top - box.bottom);
                    return aDistance - bDistance;
                });
                options[0].el.click();
                return true;
            }
            """,
            {"minuteText": minute_text},
        )
        await page.wait_for_timeout(800)
        if (clicked_options and clicked_options.get("hourDone") and minute_done and await self.schedule_value_visible(page, time_text)):
            tiktok_logger.info(f"  [-] TikTok schedule time picked: {time_text}")
            return True
        return False

    async def ensure_schedule_date_control(self, page, publish_date):
        date_text = publish_date.strftime("%Y-%m-%d")
        if await self.schedule_value_visible(page, date_text):
            return True
        # TikTok defaults the date to today after enabling scheduled publish. Only try
        # to change it when the target date is not already visible.
        return False

    async def body_contains(self, page, text):
        try:
            body_text = await page.locator("body").inner_text(timeout=1000)
            return text in body_text
        except Exception:
            return False

    async def schedule_value_visible(self, page, text):
        if await self.body_contains(page, text):
            return True
        try:
            return await page.evaluate(
                """
                (target) => {
                    const visible = (el) => {
                        if (!el) return false;
                        const style = window.getComputedStyle(el);
                        if (style.display === "none" || style.visibility === "hidden") return false;
                        const rect = el.getBoundingClientRect();
                        return rect.width > 0 && rect.height > 0;
                    };
                    const textOf = (el) => {
                        const value = "value" in el ? el.value : "";
                        return (value || el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                    };
                    return Array.from(document.querySelectorAll('input, textarea, button, div[role="button"], div.TUXInputBox, [tabindex]'))
                        .some((el) => visible(el) && textOf(el).includes(target));
                }
                """,
                text,
            )
        except Exception:
            return False

    async def pick_schedule_from_tux_controls(self, page, date_text, time_text, publish_date):
        controls = self.locator_base.locator(
            'div.TUXInputBox, button:has-text(":"), div[role="button"]:has-text(":"), '
            'button:has-text("-"), div[role="button"]:has-text("-"), '
            '[data-e2e*="schedule"], [data-tt*="schedule"]'
        )
        count = await controls.count()
        if count == 0:
            controls = page.locator(
                'div.TUXInputBox, button:has-text(":"), div[role="button"]:has-text(":"), '
                'button:has-text("-"), div[role="button"]:has-text("-"), '
                '[data-e2e*="schedule"], [data-tt*="schedule"]'
            )
            count = await controls.count()

        visible_controls = []
        for index in range(count):
            item = controls.nth(index)
            try:
                if await item.is_visible(timeout=300):
                    text = (await item.inner_text(timeout=500)).strip()
                    box = await item.bounding_box()
                    if box and box.get("width", 0) > 40 and box.get("height", 0) > 20:
                        visible_controls.append((index, text))
            except Exception:
                continue

        time_candidates = [idx for idx, text in visible_controls if ":" in text]
        date_candidates = [idx for idx, text in visible_controls if "-" in text or str(publish_date.year) in text]

        if time_candidates:
            await controls.nth(time_candidates[0]).click(timeout=3000, force=True)
            await page.wait_for_timeout(500)
            try:
                await self.choose_time_option(page, publish_date)
            except Exception as exc:
                tiktok_logger.warning(f"  [-] TikTok timepicker selection failed: {exc}")
                return False

        if date_candidates:
            await controls.nth(date_candidates[0]).click(timeout=3000, force=True)
            await page.wait_for_timeout(500)
            await self.choose_date_option(page, publish_date)

        body_text = ""
        try:
            body_text = await page.locator("body").inner_text(timeout=2000)
        except Exception:
            pass
        return await self.schedule_target_confirmed(page, publish_date)

    async def choose_time_option(self, page, publish_date):
        hour_text = publish_date.strftime("%H")
        minute_text = f"{(publish_date.minute // 5) * 5:02d}"
        hour_clicked = await self.click_timepicker_value(page, hour_text, "hour")
        if not hour_clicked:
            raise TimeoutError(f"TikTok hour option not found: {hour_text}")
        await page.wait_for_timeout(300)
        minute_clicked = await self.click_timepicker_value(page, minute_text, "minute")
        if not minute_clicked:
            raise TimeoutError(f"TikTok minute option not found: {minute_text}")

    async def click_timepicker_value(self, page, value, column):
        if column == "hour":
            selector_groups = [
                'span.tiktok-timepicker-left',
                '[class*="timepicker-left"]',
                '[class*="TimePickerLeft"]',
            ]
        else:
            selector_groups = [
                'span.tiktok-timepicker-right',
                '[class*="timepicker-right"]',
                '[class*="TimePickerRight"]',
            ]

        for selector in selector_groups:
            for base in (self.locator_base, page):
                loc = base.locator(selector)
                count = await loc.count()
                for index in range(count):
                    item = loc.nth(index)
                    try:
                        text = (await item.inner_text(timeout=500)).strip()
                        if text != value:
                            continue
                        await item.scroll_into_view_if_needed(timeout=2000)
                        await item.click(timeout=3000, force=True)
                        tiktok_logger.info(f"  [-] TikTok {column} option clicked: {value}")
                        return True
                    except Exception:
                        continue

        # Fallback for layouts without stable classes: pick exact visible text from
        # the dropdown area near the current time input.
        clicked = await page.evaluate(
            """
            ({ value, column }) => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === "none" || style.visibility === "hidden") return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };
                const textOf = (el) => (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                const box = window.__synapseScheduleTimeRect || { left: 0, right: window.innerWidth, top: 0, bottom: window.innerHeight };
                const minTop = Math.max(0, box.top - 360);
                const maxBottom = Math.min(window.innerHeight, box.bottom + 360);
                const options = Array.from(document.querySelectorAll('span, div, li, button, [role="option"]'))
                    .filter(visible)
                    .map((el) => ({ el, text: textOf(el), rect: el.getBoundingClientRect() }))
                    .filter((item) =>
                        item.text === value &&
                        item.rect.width <= 160 &&
                        item.rect.height <= 80 &&
                        item.rect.bottom >= minTop &&
                        item.rect.top <= maxBottom &&
                        item.rect.left >= box.left - 60 &&
                        item.rect.left <= box.right + 240
                    );
                if (!options.length) return false;
                options.sort((a, b) => {
                    const targetX = column === "minute" ? box.left + 85 : box.left + 20;
                    const aDistance = Math.abs(a.rect.left - targetX) + Math.min(Math.abs(a.rect.bottom - box.top), Math.abs(a.rect.top - box.bottom));
                    const bDistance = Math.abs(b.rect.left - targetX) + Math.min(Math.abs(b.rect.bottom - box.top), Math.abs(b.rect.top - box.bottom));
                    return aDistance - bDistance;
                });
                options[0].el.click();
                return true;
            }
            """,
            {"value": value, "column": column},
        )
        if clicked:
            tiktok_logger.info(f"  [-] TikTok {column} option clicked by DOM fallback: {value}")
            return True

        clicked_text_node = await page.evaluate(
            """
            ({ value, column }) => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === "none" || style.visibility === "hidden") return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };
                const box = window.__synapseScheduleTimeRect || { left: 0, right: window.innerWidth, top: 0, bottom: window.innerHeight };
                const minTop = Math.max(0, box.top - 360);
                const maxBottom = Math.min(window.innerHeight, box.bottom + 360);
                const nodes = [];
                const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                let node;
                while ((node = walker.nextNode())) {
                    if ((node.nodeValue || "").trim() !== value) continue;
                    const el = node.parentElement;
                    if (!visible(el)) continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width > 180 || rect.height > 90) continue;
                    if (rect.bottom < minTop || rect.top > maxBottom) continue;
                    if (rect.left < box.left - 80 || rect.left > box.right + 260) continue;
                    nodes.push({ el, rect });
                }
                if (!nodes.length) return false;
                nodes.sort((a, b) => {
                    const targetX = column === "minute" ? box.left + 85 : box.left + 20;
                    const aDistance = Math.abs(a.rect.left - targetX) + Math.min(Math.abs(a.rect.bottom - box.top), Math.abs(a.rect.top - box.bottom));
                    const bDistance = Math.abs(b.rect.left - targetX) + Math.min(Math.abs(b.rect.bottom - box.top), Math.abs(b.rect.top - box.bottom));
                    return aDistance - bDistance;
                });
                nodes[0].el.click();
                return true;
            }
            """,
            {"value": value, "column": column},
        )
        if clicked_text_node:
            tiktok_logger.info(f"  [-] TikTok {column} option clicked by text-node fallback: {value}")
        return bool(clicked_text_node)

    async def choose_date_option(self, page, publish_date):
        day_text = str(publish_date.day)
        locators = [
            self.locator_base.locator(f'div.calendar-wrapper span.day.valid:has-text("{day_text}")'),
            self.locator_base.locator(f'[role="option"]:has-text("{day_text}")'),
            self.locator_base.locator(f'button:has-text("{day_text}")'),
        ]
        for loc in locators:
            for index in range(await loc.count()):
                item = loc.nth(index)
                try:
                    if not await item.is_visible(timeout=300):
                        continue
                    text = (await item.inner_text(timeout=500)).strip()
                    if text != day_text:
                        continue
                    await item.click(timeout=2000, force=True)
                    return
                except Exception:
                    continue

    async def handle_upload_error(self, page):
        tiktok_logger.info("video upload error retrying.")
        select_file_button = self.locator_base.locator('button[aria-label="Select file"]')
        async with page.expect_file_chooser() as fc_info:
            await select_file_button.click()
        file_chooser = await fc_info.value
        await file_chooser.set_files(self.file_path)

    async def allow_cookie_banner(self, page):
        """Accept TikTok cookie banner so it does not cover the publish controls."""
        patterns = re.compile(r"^(全部允许|允许所有|接受所有|同意所有|Allow all|Accept all|Allow)$", re.I)
        candidates = [
            page.get_by_role("button", name=patterns),
            page.locator(
                'button:has-text("全部允许"), button:has-text("允许所有"), '
                'button:has-text("接受所有"), button:has-text("同意所有"), '
                'button:has-text("Allow all"), button:has-text("Accept all"), button:has-text("Allow"), '
                'div[role="button"]:has-text("全部允许"), div[role="button"]:has-text("允许所有"), '
                'div[role="button"]:has-text("接受所有"), div[role="button"]:has-text("同意所有"), '
                'div[role="button"]:has-text("Allow all"), div[role="button"]:has-text("Accept all"), '
                'div[role="button"]:has-text("Allow")'
            ),
            page.locator('div.TUXButton-content:has-text("Allow"), div.TUXButton-content:has-text("全部允许")'),
        ]
        for candidate in candidates:
            count = await candidate.count()
            for index in range(count):
                button = candidate.nth(index)
                try:
                    if not await button.is_visible(timeout=300):
                        continue
                    await button.click(timeout=2000, force=True)
                    await page.wait_for_timeout(800)
                    tiktok_logger.info("  [-] TikTok cookie banner accepted.")
                    return True
                except Exception:
                    continue
        return False

    async def cancel_auto_content_check_dialog(self, page):
        """Never enable TikTok automatic content checks; close the opt-in dialog if it appears."""
        try:
            body_text = await page.locator("body").inner_text(timeout=1000)
        except Exception:
            body_text = ""
        dialog_markers = (
            "开启自动内容检查",
            "Turn on automatic content check",
            "automatic content check",
        )
        if not any(marker in body_text for marker in dialog_markers):
            return False

        cancel_patterns = re.compile(r"^(取消|关闭|稍后|不了|Cancel|Close|Not now|Maybe later)$", re.I)
        candidates = [
            page.get_by_role("button", name=cancel_patterns),
            page.locator(
                'button:has-text("取消"), button:has-text("关闭"), button:has-text("稍后"), button:has-text("不了"), '
                'button:has-text("Cancel"), button:has-text("Close"), button:has-text("Not now"), button:has-text("Maybe later")'
            ),
            page.locator('[aria-label="Close"], [aria-label="关闭"]'),
        ]
        for candidate in candidates:
            count = await candidate.count()
            for index in range(count):
                button = candidate.nth(index)
                try:
                    if not await button.is_visible(timeout=300):
                        continue
                    await button.click(timeout=2000, force=True)
                    await page.wait_for_timeout(1000)
                    tiktok_logger.info("  [-] TikTok auto content check dialog cancelled.")
                    return True
                except Exception:
                    continue

        try:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(800)
            tiktok_logger.info("  [-] TikTok auto content check dialog dismissed with Escape.")
            return True
        except Exception:
            return False

    async def dismiss_publish_blockers(self, page):
        await self.allow_cookie_banner(page)
        await self.cancel_auto_content_check_dialog(page)
        await self.accept_schedule_storage_dialog(page)
        await self.dismiss_onboarding_overlay(page)
        await self.close_publish_warning_if_open(page)
        await self.close_cover_editor_if_open(page)

    async def commit_schedule_fields(self, page):
        try:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(300)
            await page.mouse.click(900, 620)
            await page.wait_for_timeout(800)
            await page.evaluate(
                """
                () => {
                    const active = document.activeElement;
                    if (active && typeof active.blur === "function") active.blur();
                }
                """
            )
            await page.wait_for_timeout(500)
        except Exception:
            pass

    async def upload(self, playwright: Playwright) -> dict:
        launch_options = {
            "headless": HEADLESS_FLAG,
            "executable_path": self.local_executable_path,
        }
        if self.proxy and self.proxy.get("server"):
            launch_options["proxy"] = self.proxy
            tiktok_logger.info(f"[Proxy] TikTok browser using {self.proxy.get('server')}")
        elif self.disable_proxy and not self.proxy:
            launch_options["env"] = {
                str(name): str(value)
                for name, value in os.environ.items()
                if str(name).lower() not in {"http_proxy", "https_proxy", "all_proxy"}
            }
            launch_options.setdefault("args", []).extend(["--no-proxy-server", "--proxy-bypass-list=*"])
        else:
            tiktok_logger.info("[Proxy] TikTok browser using default network")

        browser = await playwright.chromium.launch(**launch_options)
        context_options = self._build_account_fingerprint_context_options()
        context_options["storage_state"] = f"{self.account_file}"
        context = await browser.new_context(**context_options)
        # TikTok currently closes the upload connection when an init script is injected.
        # Keep the persisted account-level context fingerprint without JS surface overrides.
        page = await context.new_page()

        await self.goto_upload_page(page)
        await self.allow_cookie_banner(page)
        tiktok_logger.info(f'[+]Uploading-------{self.title} ({self.content_type})')

        if "tiktokstudio/upload" not in page.url:
            screenshot = await self.save_debug_screenshot(page, "unexpected_upload_url")
            raise TimeoutError(f"TikTok upload page not ready: url={page.url}; screenshot={screenshot}")

        await self.choose_base_locator(page)
        if self.content_type == "image":
            await self.wait_for_photo_upload_controls(page)
            await self.select_photo_files(page)
            await self.wait_for_photo_editor(page)
            await self.fill_photo_metadata(page)
        else:
            try:
                await page.wait_for_selector('iframe[data-tt="Upload_index_iframe"], div.upload-container', timeout=10000)
                tiktok_logger.info("Either iframe or div appeared.")
            except Exception:
                tiktok_logger.error("Neither iframe nor div appeared within the timeout.")
            await self.wait_for_upload_controls(page)
            await self.disable_publish_checks(page)
            await self.select_video_file(page)
            await self.disable_publish_checks(page)
            await self.detect_upload_status(page)
            await self.add_title_tags(page)

        if self.content_type == "image" and self.music:
            await self.select_tiktok_music(page)
        await self.dismiss_publish_blockers(page)
        if self.thumbnail_path:
            tiktok_logger.warning("  [-] thumbnail upload skipped: TikTok current cover editor blocks publish automation.")

        if self.publish_date != 0:
            await self.set_schedule_time(page, self.publish_date)

        await self.disable_publish_checks(page)
        if self.publish_date != 0 and not await self.schedule_publish_button_ready(page):
            await self.set_schedule_time(page, self.publish_date)
            await self.disable_publish_checks(page)
        await self.allow_cookie_banner(page)
        await self.save_debug_screenshot(page, "before_publish_click")
        if self.content_type == "image" and self.music:
            from platforms.tiktok.music import verify_music_on_form

            await verify_music_on_form(page, self.music)
        if self.publish_date != 0:
            await self.scroll_to_publish_controls(page)
            await self.click_primary_publish_button(page)
            await page.wait_for_url(re.compile(r"/tiktokstudio/content"), timeout=20000)
            await self.verify_tiktok_publish_result(page)
            tiktok_logger.success("  [-] TikTok scheduled publish success")
        else:
            await self.click_publish(page)
        await self.save_debug_screenshot(page, "after_publish_click")
        video_id = await self.get_last_video_id(page)
        tiktok_logger.success(f"video_id: {video_id}")

        try:
            await asyncio.wait_for(context.storage_state(path=f"{self.account_file}"), timeout=20)  # save cookie
            tiktok_logger.info('  [-] update cookie！')
        except Exception as exc:
            tiktok_logger.warning(f"  [-] update cookie skipped: {exc}")
        await asyncio.sleep(2)  # close delay for look the video status
        # close all
        try:
            await asyncio.wait_for(context.close(), timeout=10)
        except Exception as exc:
            tiktok_logger.warning(f"  [-] close context skipped: {exc}")
        try:
            await asyncio.wait_for(browser.close(), timeout=10)
        except Exception as exc:
            tiktok_logger.warning(f"  [-] close browser skipped: {exc}")

        return {
            "success": True,
            "message": "TikTok 上传成功",
            "video_id": video_id or "",
            "video_url": f"https://www.tiktok.com/tiktokstudio/content" if video_id else "https://www.tiktok.com/tiktokstudio/content",
            "title": self.title,
            "thumbnail": self.thumbnail_path or "",
            "fingerprint_status": "stable" if self.fingerprint else "default",
            "file_path": self.file_path,
            "content_type": self.content_type,
            "music": self.music,
        }

    async def select_video_file(self, page):
        # TikTok deliberately keeps this input hidden behind the styled
        # "Select video" button.  A visibility check therefore skips the
        # real upload control on some Studio versions.  Prefer the attached
        # input directly and verify that the selection actually took effect.
        try:
            await self._wait_for_video_upload_entry(page, timeout_ms=15000)
        except Exception as exc:
            screenshot = await self.save_debug_screenshot(page, "video_file_input_missing")
            raise TimeoutError(
                "TikTok 上传页未加载真实文件控件或可用的选择视频按钮，当前页面不能开始视频上传"
                + (f"; screenshot={screenshot}" if screenshot else "")
            ) from exc

        file_input_candidates = [
            page.locator('input[type="file"][accept*="video" i]'),
            self.locator_base.locator('input[type="file"][accept*="video" i]'),
        ]
        last_error = None

        for candidate in file_input_candidates:
            count = await candidate.count()
            for index in range(count):
                file_input = candidate.nth(index)
                try:
                    await file_input.wait_for(state="attached", timeout=1500)
                    await file_input.set_input_files(self.file_path, timeout=30000)
                    if await self._video_file_selection_confirmed(page, file_input):
                        return
                    last_error = RuntimeError("TikTok 文件选择后未检测到上传状态")
                except Exception as exc:
                    last_error = exc

        select_video_pattern = re.compile(r"(Select video|选择视频|选择要上传的视频)", re.I)
        candidates = [
            page.get_by_role("button", name=select_video_pattern),
            self.locator_base.get_by_role("button", name=select_video_pattern),
            page.get_by_text(select_video_pattern).locator(".."),
            page.locator('button:has-text("Select video")'),
            page.locator('button:has-text("选择视频")'),
            self.locator_base.locator('button:has-text("Select video")'),
            self.locator_base.locator('button:has-text("选择视频")'),
        ]

        last_error = None
        for candidate in candidates:
            count = await candidate.count()
            for index in range(count):
                button = candidate.nth(index)
                try:
                    if not await button.is_visible(timeout=1000):
                        continue
                    await button.scroll_into_view_if_needed(timeout=1000)
                    async with page.expect_file_chooser(timeout=10000) as fc_info:
                        await button.click(timeout=3000, force=True)
                    file_chooser = await fc_info.value
                    await file_chooser.set_files(self.file_path)
                    if await self._video_file_selection_confirmed(page):
                        return
                    last_error = RuntimeError("TikTok 文件选择器已返回，但页面未进入上传状态")
                except Exception as exc:
                    last_error = exc

        screenshot = await self.save_debug_screenshot(page, "select_video_failed")
        body_text = ""
        try:
            body_text = (await page.locator("body").inner_text(timeout=2000))[:1000]
        except Exception:
            pass
        raise TimeoutError(
            "TikTok select video button not usable"
            + (f"; screenshot={screenshot}" if screenshot else "")
            + (f"; last_error={last_error}" if last_error else "")
            + (f"; page_text={body_text}" if body_text else "")
        )

    async def _wait_for_video_upload_entry(self, page, timeout_ms=15000):
        """Wait for either TikTok's hidden file input or its real button."""
        select_pattern = re.compile(r"^(Select video|选择视频)$", re.I)
        deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
        while asyncio.get_running_loop().time() < deadline:
            try:
                buttons = page.locator("button").filter(has_text=select_pattern)
                for index in range(await buttons.count()):
                    if await buttons.nth(index).is_visible(timeout=300):
                        return "button"
            except Exception:
                pass
            try:
                # The sidebar can contain an unrelated hidden file input.
                # Only accept a video input while the upload panel itself is
                # rendered, which is indicated by the select-video text.
                video_input = page.locator('input[type="file"][accept*="video" i]')
                body_text = await page.locator("body").inner_text(timeout=500)
                has_upload_panel = bool(
                    re.search(r"选择要上传的视频|Select video|选择视频", body_text, re.I)
                )
                if has_upload_panel and await video_input.count():
                    return "input"
            except Exception:
                pass
            await page.wait_for_timeout(500)
        raise TimeoutError("TikTok 视频上传入口未就绪")

    async def _video_file_selection_confirmed(self, page, file_input=None):
        """Return whether TikTok accepted the selected video file.

        The file input may disappear immediately after React takes ownership
        of the file.  In that case the editor text is the reliable evidence;
        when it remains attached, checking ``files.length`` is sufficient.
        """
        # The browser upload is asynchronous: TikTok may need several
        # seconds for auth, chunk upload and editor hydration after
        # ``set_input_files`` returns.  Do not treat the still-visible file
        # input as success; wait for the actual editor/upload markers.
        deadline = asyncio.get_running_loop().time() + 12
        while asyncio.get_running_loop().time() < deadline:
            try:
                body_text = await page.locator("body").inner_text(timeout=1500)
            except Exception:
                body_text = ""
            normalized = re.sub(r"\s+", " ", body_text).strip().lower()
            uploaded_markers = (
                ("已上传" in normalized and "替换" in normalized),
                ("uploaded" in normalized and "replace" in normalized),
                "详细信息" in normalized and "视频描述" in normalized,
                "video description" in normalized and "replace" in normalized,
                "/tiktokstudio/upload/post" in (page.url or "").lower(),
            )
            if any(uploaded_markers):
                return True
            await page.wait_for_timeout(500)
        return False

    async def wait_for_photo_upload_controls(self, page):
        """Switch to TikTok Studio's photo mode and wait for its file input."""
        # The Studio shell is server-rendered first and hydrates the Video /
        # Photo tabs a few seconds later.  The video path already retries this
        # transition; image publishing must do the same or it can inspect the
        # initial loading spinner and fail before the tab exists.
        photo_pattern = re.compile(r"^(Photos?|照片)$", re.I)
        last_error = None
        for attempt in range(1, 4):
            try:
                await page.wait_for_timeout(1500)
                clicked = False
                candidates = [
                    page.get_by_role("tab", name=photo_pattern),
                    page.get_by_text(photo_pattern, exact=True),
                    page.locator(
                        '[role="tab"], button, a, [data-e2e], div, span'
                    ).filter(has_text=photo_pattern),
                ]
                # Keep polling the hydrated DOM for up to 15 seconds.  This
                # avoids treating the transient white loading shell as a
                # missing Photo tab.
                deadline = asyncio.get_running_loop().time() + 15
                while not clicked and asyncio.get_running_loop().time() < deadline:
                    for candidate in candidates:
                        for index in range(await candidate.count()):
                            try:
                                item = candidate.nth(index)
                                if await item.is_visible(timeout=300):
                                    await item.scroll_into_view_if_needed(timeout=1000)
                                    await item.click(force=True, timeout=3000)
                                    clicked = True
                                    break
                            except Exception:
                                continue
                        if clicked:
                            break
                    if clicked:
                        break
                    try:
                        clicked = bool(await page.evaluate(
                            """
                            () => {
                              const names = new Set(["photo", "photos", "照片"]);
                              const visible = (el) => {
                                const style = getComputedStyle(el);
                                const rect = el.getBoundingClientRect();
                                return style.display !== "none" &&
                                  style.visibility !== "hidden" &&
                                  rect.width > 0 && rect.height > 0;
                              };
                              const text = (el) => (el.innerText || el.textContent || "")
                                .replace(/\\s+/g, " ").trim().toLowerCase();
                              const matches = Array.from(document.querySelectorAll(
                                'button, [role="tab"], a, [data-e2e], div, span'
                              )).filter((el) => visible(el) && names.has(text(el)));
                              matches.sort((a, b) => {
                                const ar = a.getBoundingClientRect();
                                const br = b.getBoundingClientRect();
                                return (ar.width * ar.height) - (br.width * br.height);
                              });
                              if (!matches.length) return false;
                              matches[0].click();
                              return true;
                            }
                            """
                        ))
                    except Exception:
                        clicked = False
                    if not clicked:
                        await page.wait_for_timeout(500)

                if not clicked:
                    raise TimeoutError("TikTok 图文入口未找到 Photos 标签")

                try:
                    await page.wait_for_url(re.compile(r"[?&]tab=photo"), timeout=10000)
                except Exception:
                    pass
                await page.wait_for_timeout(1200)
                deadline = asyncio.get_running_loop().time() + 15
                while asyncio.get_running_loop().time() < deadline:
                    image_input = page.locator('input[type="file"][accept*="image" i]')
                    if await image_input.count():
                        return
                    # A few Studio builds omit the accept attribute; once the
                    # photo tab is active, a generic file input is acceptable.
                    if "tab=photo" in (page.url or "").lower() and await page.locator(
                        'input[type="file"]'
                    ).count():
                        return
                    await page.wait_for_timeout(400)
                raise TimeoutError("TikTok 图文文件控件未出现")
            except Exception as exc:
                last_error = exc
                if attempt < 3:
                    tiktok_logger.info(
                        "  [-] photo upload controls not ready, retrying page load (%s/3)",
                        attempt,
                    )
                    try:
                        await page.reload(wait_until="domcontentloaded", timeout=60000)
                        await page.wait_for_timeout(3000)
                    except Exception as reload_exc:
                        last_error = reload_exc

        screenshot = await self.save_debug_screenshot(page, "photo_upload_controls_missing")
        raise TimeoutError(
            "TikTok 图文上传控件未加载"
            + (f"; screenshot={screenshot}" if screenshot else "")
            + (f"; last_error={last_error}" if last_error else "")
        )

    async def select_photo_files(self, page):
        paths = self.image_paths or [self.file_path]
        input_candidates = [
            page.locator('input[type="file"][accept*="image" i]'),
            self.locator_base.locator('input[type="file"][accept*="image" i]'),
            page.locator('input[type="file"]'),
        ]
        last_error = None
        for candidate in input_candidates:
            for index in range(await candidate.count()):
                try:
                    item = candidate.nth(index)
                    await item.set_input_files(paths, timeout=30000)
                    return
                except Exception as exc:
                    last_error = exc
        screenshot = await self.save_debug_screenshot(page, "select_photo_failed")
        raise TimeoutError(
            "TikTok 图文图片上传失败"
            + (f"; screenshot={screenshot}" if screenshot else "")
            + (f"; last_error={last_error}" if last_error else "")
        )

    async def wait_for_photo_editor(self, page, timeout_seconds=120):
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            try:
                body = await page.locator("body").inner_text(timeout=1500)
            except Exception:
                body = ""
            if ("Add sound" in body or "添加音乐" in body) and (
                "photo uploaded" in body or "张照片" in body
            ):
                return
            await page.wait_for_timeout(1000)
        screenshot = await self.save_debug_screenshot(page, "photo_editor_timeout")
        raise TimeoutError(
            "TikTok 图文编辑器加载超时"
            + (f"; screenshot={screenshot}" if screenshot else "")
        )

    async def fill_photo_metadata(self, page):
        """Fill TikTok photo title and long description separately."""
        title_input = page.locator('input[placeholder="Add a catchy title"], input[placeholder*="标题"]').first
        if await title_input.count() and await title_input.is_visible(timeout=1000):
            await title_input.fill(self.title.splitlines()[0].strip())

        editor = page.locator('div.public-DraftEditor-content[contenteditable="true"], [contenteditable="true"][role="combobox"]').first
        if not await editor.count() or not await editor.is_visible(timeout=1500):
            raise TimeoutError("TikTok 图文详细描述编辑器未找到")
        await editor.click(force=True)
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Delete")
        if self.description:
            await page.keyboard.insert_text(self.description)
        for tag in self.tags:
            clean_tag = str(tag or "").strip().lstrip("#")
            if not clean_tag:
                continue
            await page.keyboard.press("Enter")
            await page.keyboard.insert_text("#" + clean_tag)
            await self._click_first_topic_suggestion(page)
            await page.keyboard.press("End")
            await page.keyboard.press("Space")

    async def select_tiktok_music(self, page):
        from platforms.tiktok.music import select_music_from_source

        evidence = await select_music_from_source(page, self.music)
        if evidence.get("verified") is not True or evidence.get("music_id") != str(self.music.get("music_id") or "").strip():
            raise RuntimeError("TikTok 未确认选中原音乐版本，已停止发布，请重新选择背景音乐")
        self.music = evidence
        tiktok_logger.info(
            "  [-] TikTok photo music selected: id={} source={} verification={}",
            evidence.get("music_id"), evidence.get("source"), evidence.get("verification"),
        )
        return evidence

    async def wait_for_upload_controls(self, page):
        """Wait until TikTok Studio fully renders upload controls."""
        last_error = None

        for attempt in range(1, 4):
            try:
                # The visible upload panel can be server-rendered before the
                # React file input is hydrated.  Text-only checks are not
                # sufficient and caused a 90-second false timeout later.
                await page.wait_for_timeout(1500)
                await self._wait_for_video_upload_entry(page, timeout_ms=30000)
                await page.wait_for_timeout(500)
                video_input_count = await page.locator(
                    'input[type="file"][accept*="video" i]'
                ).count()
                video_button_count = await page.locator("button").filter(
                    has_text=re.compile(r"^(Select video|选择视频)$", re.I)
                ).count()
                if not video_input_count and not video_button_count:
                    raise RuntimeError("TikTok 文件控件刚加载后消失")
                return
            except Exception as exc:
                last_error = exc
                if attempt < 3:
                    tiktok_logger.info(
                        "  [-] upload file input not ready, retrying page load (%s/3)",
                        attempt,
                    )
                    try:
                        await page.reload(wait_until="domcontentloaded", timeout=60000)
                        await page.wait_for_timeout(3000)
                    except Exception as reload_exc:
                        last_error = reload_exc

        screenshot = await self.save_debug_screenshot(page, "upload_controls_not_ready")
        raise TimeoutError(
            "TikTok upload controls not ready"
            + (f"; screenshot={screenshot}" if screenshot else "")
            + (f"; last_error={last_error}" if last_error else "")
        )

    async def goto_upload_page(self, page):
        upload_url = "https://www.tiktok.com/tiktokstudio/upload?lang=en"
        last_error = None
        for attempt in range(1, 4):
            try:
                await page.goto("about:blank", wait_until="commit", timeout=10000)
                await page.goto(upload_url, wait_until="commit", timeout=60000)
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=30000)
                except Exception:
                    pass
                if "tiktokstudio/upload" in page.url:
                    return
            except Exception as exc:
                last_error = exc
                tiktok_logger.warning(f"  [-] open TikTok upload page failed ({attempt}/3): {exc}")
                await page.wait_for_timeout(2000 * attempt)

        screenshot = await self.save_debug_screenshot(page, "goto_upload_failed")
        raise TimeoutError(
            "TikTok upload page navigation failed"
            + (f"; screenshot={screenshot}" if screenshot else "")
            + (f"; last_error={last_error}" if last_error else "")
        )

    async def dismiss_onboarding_overlay(self, page):
        """TikTok Studio sometimes shows a first-use tour overlay that blocks editor clicks."""
        for _ in range(5):
            try:
                overlay = page.locator('#react-joyride-portal, [data-test-id="overlay"]')
                if not await overlay.count():
                    return

                for text in ("Skip", "Done", "Got it", "Close", "Next"):
                    button = page.get_by_role("button", name=re.compile(text, re.I))
                    if await button.count():
                        await button.first.click(timeout=1000)
                        await page.wait_for_timeout(500)
                        break
                else:
                    await page.keyboard.press("Escape")
                    await page.wait_for_timeout(300)

                if not await overlay.count():
                    return

                await page.evaluate(
                    """
                    () => {
                        document
                            .querySelectorAll('#react-joyride-portal, [data-test-id="overlay"]')
                            .forEach((el) => el.remove());
                        document.body.style.overflow = 'auto';
                    }
                    """
                )
                await page.wait_for_timeout(300)
            except Exception as exc:
                tiktok_logger.warning(f"  [-] dismiss onboarding overlay failed: {exc}")
                return

    async def add_title_tags(self, page):
        await self.dismiss_onboarding_overlay(page)
        editor_candidates = [
            self.locator_base.locator('div.public-DraftEditor-content'),
            page.locator('div.public-DraftEditor-content'),
            page.locator('[contenteditable="true"][role="combobox"]'),
            page.locator('[contenteditable="true"]'),
            page.locator('textarea'),
        ]

        editor_locator = None
        for candidate in editor_candidates:
            count = await candidate.count()
            for index in range(count):
                item = candidate.nth(index)
                try:
                    if not await item.is_visible(timeout=500):
                        continue
                    box = await item.bounding_box()
                    if not box or box.get("width", 0) < 100 or box.get("height", 0) < 20:
                        continue
                    editor_locator = item
                    break
                except Exception:
                    continue
            if editor_locator:
                break

        if not editor_locator:
            screenshot = await self.save_debug_screenshot(page, "caption_editor_missing")
            raise TimeoutError(f"TikTok caption editor not found; screenshot={screenshot}")

        await editor_locator.click(force=True)
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Delete")
        await page.wait_for_timeout(500)
        await page.keyboard.insert_text(self.title)
        await page.wait_for_timeout(500)
        await page.keyboard.press("End")

        # tag part
        for index, tag in enumerate(self.tags, start=1):
            tiktok_logger.info("Setting the %s tag" % index)
            await page.keyboard.press("End")
            await page.keyboard.press("Enter")
            await page.keyboard.insert_text("#" + str(tag).strip().lstrip("#"))
            if not await self._click_first_topic_suggestion(page):
                screenshot = await self.save_debug_screenshot(page, "topic_suggestion_missing")
                raise RuntimeError(
                    f"TikTok tag #{tag} has no selectable topic suggestion; screenshot={screenshot}"
                )
            await page.keyboard.press("End")
            await page.keyboard.press("Space")

    async def _click_first_topic_suggestion(self, page, timeout_ms: int = 3000) -> bool:
        selectors = (
            "[role='listbox'] [role='option']",
            "[data-e2e*='hashtag']",
            "[data-e2e*='mention'] [role='option']",
            "[class*='mention'] [class*='item']",
            "[class*='suggest'] [class*='item']",
        )
        deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
        while asyncio.get_running_loop().time() < deadline:
            for selector in selectors:
                try:
                    items = page.locator(selector)
                    for index in range(min(await items.count(), 5)):
                        item = items.nth(index)
                        if await item.is_visible(timeout=200):
                            await item.click(timeout=1500)
                            await page.wait_for_timeout(250)
                            return True
                except Exception:
                    continue
            await page.wait_for_timeout(150)
        return False

    async def upload_thumbnails(self, page):
        await self.locator_base.locator(".cover-container").click()
        await self.locator_base.locator(".cover-edit-container >> text=Upload cover").click()
        async with page.expect_file_chooser() as fc_info:
            await self.locator_base.locator(".upload-image-upload-area").click()
            file_chooser = await fc_info.value
            await file_chooser.set_files(self.thumbnail_path)
        await self.locator_base.locator('div.cover-edit-panel:not(.hide-panel)').get_by_role(
            "button", name="Confirm").click()
        await page.wait_for_timeout(3000)  # wait 3s, fix it later

    async def close_cover_editor_if_open(self, page):
        """Return from TikTok's cover editor when thumbnail handling leaves it open."""
        publish_button = page.get_by_role("button", name=re.compile(r"^(Post|Publish|发布)$", re.I))
        for index in range(await publish_button.count()):
            try:
                if await publish_button.nth(index).is_visible(timeout=300):
                    return
            except Exception:
                continue

        cover_editor_open = False
        for candidate in (
            page.get_by_text(re.compile(r"^(编辑封面|Edit cover)$", re.I)),
            page.get_by_role("button", name=re.compile(r"^(保存|Save)$", re.I)),
        ):
            for index in range(await candidate.count()):
                try:
                    if await candidate.nth(index).is_visible(timeout=300):
                        cover_editor_open = True
                        break
                except Exception:
                    continue
            if cover_editor_open:
                break

        if not cover_editor_open:
            return

        save_patterns = re.compile(r"^(保存|Save|确认|Confirm)$", re.I)
        close_patterns = re.compile(r"^(取消|Cancel|返回|Back)$", re.I)
        last_error = None

        for candidates in (
            [page.get_by_role("button", name=save_patterns), page.locator('button:has-text("保存"), button:has-text("Save")')],
            [page.get_by_role("button", name=close_patterns), page.locator('button:has-text("取消"), button:has-text("Cancel")')],
        ):
            for candidate in candidates:
                count = await candidate.count()
                for index in range(count):
                    button = candidate.nth(index)
                    try:
                        if not await button.is_visible(timeout=500):
                            continue
                        await button.click(timeout=3000, force=True)
                        await page.wait_for_timeout(2000)
                        for button_index in range(await publish_button.count()):
                            try:
                                if await publish_button.nth(button_index).is_visible(timeout=300):
                                    return
                            except Exception:
                                continue

                        still_open = False
                        for text_candidate in (
                            page.get_by_text(re.compile(r"^(编辑封面|Edit cover)$", re.I)),
                            page.get_by_role("button", name=re.compile(r"^(保存|Save)$", re.I)),
                        ):
                            for text_index in range(await text_candidate.count()):
                                try:
                                    if await text_candidate.nth(text_index).is_visible(timeout=300):
                                        still_open = True
                                        break
                                except Exception:
                                    continue
                            if still_open:
                                break
                        if not still_open:
                            return
                    except Exception as exc:
                        last_error = exc

        try:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(1000)
        except Exception as exc:
            last_error = exc

        for button_index in range(await publish_button.count()):
            try:
                if await publish_button.nth(button_index).is_visible(timeout=300):
                    return
            except Exception:
                continue

        cover_still_open = False
        for candidate in (
            page.get_by_text(re.compile(r"^(编辑封面|Edit cover)$", re.I)),
            page.get_by_role("button", name=re.compile(r"^(保存|Save)$", re.I)),
        ):
            for index in range(await candidate.count()):
                try:
                    if await candidate.nth(index).is_visible(timeout=300):
                        cover_still_open = True
                        break
                except Exception:
                    continue
            if cover_still_open:
                break

        if cover_still_open:
            screenshot = await self.save_debug_screenshot(page, "cover_editor_close_failed")
            raise TimeoutError(
                "TikTok cover editor did not close"
                + (f"; screenshot={screenshot}" if screenshot else "")
                + (f"; last_error={last_error}" if last_error else "")
            )

    async def close_publish_warning_if_open(self, page):
        """Dismiss TikTok's content-check details modal so the normal publish button can be clicked."""
        try:
            body_text = await page.locator("body").inner_text(timeout=1000)
        except Exception:
            body_text = ""

        if "内容可能受限" not in body_text and "Content may be limited" not in body_text:
            return False

        close_candidates = [
            page.get_by_role("button", name=re.compile(r"^(关闭|Close)$", re.I)),
            page.locator('button[aria-label="Close"], [aria-label="Close"], [aria-label="关闭"]'),
            page.locator('svg').locator('xpath=ancestor::*[@role="button" or self::button][1]'),
        ]
        last_error = None
        for candidate in close_candidates:
            count = await candidate.count()
            for index in range(count):
                item = candidate.nth(index)
                try:
                    if not await item.is_visible(timeout=300):
                        continue
                    box = await item.bounding_box()
                    if not box:
                        continue
                    if box["x"] < 700 or box["y"] > 180:
                        continue
                    await item.click(timeout=2000, force=True)
                    await page.wait_for_timeout(1000)
                    return True
                except Exception as exc:
                    last_error = exc

        try:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(1000)
            return True
        except Exception as exc:
            last_error = exc

        screenshot = await self.save_debug_screenshot(page, "publish_warning_close_failed")
        raise TimeoutError(
            "TikTok publish warning modal did not close"
            + (f"; screenshot={screenshot}" if screenshot else "")
            + (f"; last_error={last_error}" if last_error else "")
        )

    async def disable_publish_checks(self, page):
        await self.disable_content_quick_check(page, ["音乐版权检查", "Music copyright check"], strict=False)
        await self.disable_content_quick_check(page, ["内容快速检查", "Content quick check"], strict=False)
        await self.cancel_auto_content_check_dialog(page)
        return True

    async def disable_content_quick_check(self, page, labels=None, strict=True):
        """Turn off TikTok's content quick check before publish to avoid the blocking warning modal."""
        labels = labels or ["内容快速检查", "Content quick check"]
        last_result = None

        for _ in range(3):
            click_result = await page.evaluate(
                """
                (labels) => {
                    const visible = (el) => {
                        if (!el) return false;
                        const style = window.getComputedStyle(el);
                        if (style.visibility === "hidden" || style.display === "none") return false;
                        const rect = el.getBoundingClientRect();
                        return rect.width > 0 && rect.height > 0;
                    };
                    const textOf = (el) => (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                    const checkedOf = (control) => control.getAttribute("aria-checked") === "true" || control.checked === true;
                    const textNodes = [];
                    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                    let node;
                    while ((node = walker.nextNode())) {
                        const raw = (node.nodeValue || "").replace(/\\s+/g, " ").trim();
                        if (!raw || !labels.some((item) => raw.includes(item))) continue;
                        const label = node.parentElement;
                        if (!visible(label)) continue;
                        textNodes.push(label);
                    }

                    for (const label of textNodes) {
                        const labelText = textOf(label);
                        const labelRect = label.getBoundingClientRect();
                        const labelCenterY = labelRect.top + labelRect.height / 2;
                        let container = label;
                        let best = null;
                        for (let depth = 0; depth < 8 && container; depth += 1, container = container.parentElement) {
                            const controls = Array.from(
                                container.querySelectorAll('[role="switch"], [aria-checked], input[type="checkbox"]')
                            ).filter(visible);

                            for (const control of controls) {
                                const rect = control.getBoundingClientRect();
                                if (rect.width < 12 || rect.height < 12 || rect.width > 120 || rect.height > 80) continue;
                                if (rect.left < labelRect.left) continue;
                                const score = Math.abs((rect.top + rect.height / 2) - labelCenterY);
                                if (!best || score < best.score) best = { control, score, rect };
                            }
                        }

                        if (!best || best.score > 40) continue;
                        const control = best.control;
                        const aria = control.getAttribute("aria-checked");
                        const disabled = control.disabled || control.getAttribute("aria-disabled") === "true";
                        if (disabled) continue;
                        if (!checkedOf(control) && aria !== null) {
                            return { clicked: false, alreadyOff: true, text: labelText, aria, score: best.score };
                        }
                        control.scrollIntoView({ block: "center", inline: "nearest" });
                        control.click();
                        return {
                            clicked: true,
                            alreadyOff: false,
                            text: labelText,
                            aria,
                            score: best.score,
                        };
                    }
                    return null;
                }
                """,
                labels,
            )

            if not click_result:
                return False

            last_result = click_result
            if click_result.get("alreadyOff"):
                await self.cancel_auto_content_check_dialog(page)
                return True

            await page.wait_for_timeout(1000)
            if await self.cancel_auto_content_check_dialog(page):
                return True
            await self.confirm_stop_check_dialog(page)

            still_checked = await page.evaluate(
                """
                (labels) => {
                    const visible = (el) => {
                        if (!el) return false;
                        const style = window.getComputedStyle(el);
                        if (style.visibility === "hidden" || style.display === "none") return false;
                        const rect = el.getBoundingClientRect();
                        return rect.width > 0 && rect.height > 0;
                    };
                    const textOf = (el) => (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                    const textNodes = [];
                    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                    let node;
                    while ((node = walker.nextNode())) {
                        const raw = (node.nodeValue || "").replace(/\\s+/g, " ").trim();
                        if (!raw || !labels.some((item) => raw.includes(item))) continue;
                        const label = node.parentElement;
                        if (visible(label)) textNodes.push(label);
                    }
                    for (const label of textNodes) {
                        const labelRect = label.getBoundingClientRect();
                        const labelCenterY = labelRect.top + labelRect.height / 2;
                        let container = label;
                        let best = null;
                        for (let depth = 0; depth < 8 && container; depth += 1, container = container.parentElement) {
                            const controls = Array.from(
                                container.querySelectorAll('[role="switch"], [aria-checked], input[type="checkbox"]')
                            ).filter(visible);
                            for (const control of controls) {
                                const rect = control.getBoundingClientRect();
                                if (rect.width < 12 || rect.height < 12 || rect.width > 120 || rect.height > 80) continue;
                                if (rect.left < labelRect.left) continue;
                                const score = Math.abs((rect.top + rect.height / 2) - labelCenterY);
                                if (!best || score < best.score) best = { control, score };
                            }
                        }
                        if (best && best.score <= 40) {
                            return best.control.getAttribute("aria-checked") === "true" || best.control.checked === true;
                        }
                    }
                    return false;
                }
                """,
                labels,
            )
            if not still_checked:
                tiktok_logger.info(f"  [-] TikTok check disabled: {labels}")
                return True

        screenshot = await self.save_debug_screenshot(page, "content_quick_check_disable_failed")
        if strict:
            raise TimeoutError(
                "TikTok content quick check did not disable"
                + (f"; screenshot={screenshot}" if screenshot else "")
                + (f"; last_result={last_result}" if last_result else "")
            )
        tiktok_logger.warning(
            "  [-] TikTok check disable skipped/failed: "
            + ",".join(labels)
            + (f"; screenshot={screenshot}" if screenshot else "")
            + (f"; last_result={last_result}" if last_result else "")
        )
        return False

    async def confirm_stop_check_dialog(self, page):
        try:
            body_text = await page.locator("body").inner_text(timeout=1000)
        except Exception:
            body_text = ""
        if "停止" not in body_text and "Stop" not in body_text:
            return False

        stop_patterns = re.compile(r"^(停止|Stop)$", re.I)
        candidates = [
            page.get_by_role("button", name=stop_patterns),
            page.locator('button:has-text("停止"), button:has-text("Stop")'),
        ]
        for candidate in candidates:
            count = await candidate.count()
            for index in range(count):
                button = candidate.nth(index)
                try:
                    if not await button.is_visible(timeout=300):
                        continue
                    await button.click(timeout=2000, force=True)
                    await page.wait_for_timeout(1000)
                    return True
                except Exception:
                    continue
        return False

    async def change_language(self, page):
        # set the language to english
        await page.goto("https://www.tiktok.com?lang=en", wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_selector('[data-e2e="nav-more-menu"]', timeout=10000)
        # 已经设置为英文, 省略这个步骤
        if await page.locator('[data-e2e="nav-more-menu"]').text_content() == "More":
            return

        await page.locator('[data-e2e="nav-more-menu"]').click()
        await page.locator('[data-e2e="language-select"]').click()
        await page.locator('#creator-tools-selection-menu-header >> text=English (US)').click()

    async def click_publish(self, page):
        last_error = None

        for _ in range(120):
            try:
                await self.dismiss_publish_blockers(page)
                try:
                    body_text = await page.locator("body").inner_text(timeout=1000)
                except Exception:
                    body_text = ""
                if "/tiktokstudio/content" in page.url:
                    await self.verify_tiktok_publish_result(page)
                    tiktok_logger.success("  [-] video published success")
                    return
                if "tiktokstudio/upload" not in page.url and "何时发布" not in body_text and "When to post" not in body_text:
                    last_error = RuntimeError(f"TikTok left upload page before publish: url={page.url}")
                    await asyncio.sleep(1)
                    continue
                if self.publish_date == 0:
                    await self.disable_publish_checks(page)
                elif not await self.schedule_target_confirmed(page, self.publish_date):
                    last_error = RuntimeError("TikTok scheduled time changed before publish click")
                    await self.save_debug_screenshot(page, "schedule_changed_before_click")
                    await asyncio.sleep(1)
                    continue
                await self.allow_cookie_banner(page)
                await self.scroll_to_publish_controls(page)
                await page.wait_for_timeout(500)

                if "/tiktokstudio/content" in page.url:
                    await self.verify_tiktok_publish_result(page)
                    tiktok_logger.success("  [-] video published success")
                    return

                clicked = await self.click_primary_publish_button(page)

                if clicked:
                    try:
                        await page.wait_for_url(re.compile(r"/tiktokstudio/content"), timeout=15000)
                        await self.verify_tiktok_publish_result(page)
                        tiktok_logger.success("  [-] video published success")
                        return
                    except Exception as exc:
                        if self.is_terminal_publish_result_error(exc):
                            raise
                        last_error = exc

                tiktok_logger.info("  [-] video publishing")
                await asyncio.sleep(1)
            except TaskCancelled:
                raise
            except Exception as exc:
                if self.is_terminal_publish_result_error(exc):
                    raise
                last_error = exc
                tiktok_logger.warning(f"  [-] TikTok publish click loop retry: {exc}")
                tiktok_logger.info("  [-] video publishing")
                await asyncio.sleep(1)

        screenshot = await self.save_debug_screenshot(page, "publish_timeout")
        body_text = ""
        try:
            body_text = (await page.locator("body").inner_text(timeout=2000))[:1000]
        except Exception:
            pass
        raise TimeoutError(
            "TikTok publish button timeout"
            + (f"; screenshot={screenshot}" if screenshot else "")
            + (f"; last_error={last_error}" if last_error else "")
            + (f"; page_text={body_text}" if body_text else "")
        )

    async def scroll_to_publish_controls(self, page):
        """TikTok Studio uses nested scroll containers; scroll all of them down."""
        try:
            await page.evaluate(
                """
                () => {
                    const scrollToBottom = (el) => {
                        if (!el) return;
                        try {
                            el.scrollTop = el.scrollHeight;
                            el.dispatchEvent(new Event("scroll", { bubbles: true }));
                        } catch (_) {}
                    };
                    scrollToBottom(document.scrollingElement || document.documentElement);
                    scrollToBottom(document.body);
                    for (const el of Array.from(document.querySelectorAll("*"))) {
                        const style = window.getComputedStyle(el);
                        const canScroll = /(auto|scroll)/.test(style.overflowY || "") || el.scrollHeight > el.clientHeight + 40;
                        if (canScroll) scrollToBottom(el);
                    }
                }
                """
            )
            await page.wait_for_timeout(500)
        except Exception as exc:
            tiktok_logger.warning(f"  [-] TikTok scroll to publish controls failed: {exc}")

    async def wait_content_quick_check_for_scheduled_publish(self, page, timeout_seconds=720):
        deadline = asyncio.get_event_loop().time() + timeout_seconds
        while asyncio.get_event_loop().time() < deadline:
            try:
                body_text = await page.locator("body").inner_text(timeout=2000)
            except Exception:
                body_text = ""

            if "正在检查" not in body_text and "checking" not in body_text.lower():
                return True

            await self.save_debug_screenshot(page, "content_check_waiting")
            tiktok_logger.info("  [-] TikTok content quick check is still running; waiting before scheduled publish.")
            await page.wait_for_timeout(15000)
        screenshot = await self.save_debug_screenshot(page, "content_check_timeout")
        tiktok_logger.warning(f"  [-] TikTok content quick check timeout; continuing. screenshot={screenshot}")
        return False

    def is_terminal_publish_result_error(self, exc):
        message = str(exc)
        return (
            "saved as draft" in message
            or "scheduled post not visible" in message
            or "TikTok publish did not complete" in message
        )

    @staticmethod
    def get_publish_button_horizontal_bounds(viewport_width):
        """Return the full viewport range for TikTok Studio publish controls.

        TikTok has moved the primary publish button between the editor column
        and the left edge of the page.  A fixed editor-column range can hide a
        real, visible button, so horizontal positioning is intentionally left
        to the DOM/text/visibility checks below.
        """
        width = max(float(viewport_width or 1280), 1.0)
        return {
            "min_x": 0.0,
            "max_x": width,
        }

    async def click_primary_publish_button(self, page):
        is_scheduled = self.publish_date != 0
        button_names = ["预约发布", "Schedule", "Schedule video"] if is_scheduled else ["发布", "Post", "Publish"]
        viewport = page.viewport_size or {"width": 1280, "height": 768}
        horizontal_bounds = self.get_publish_button_horizontal_bounds(viewport.get("width"))
        button_search = {"names": button_names, **horizontal_bounds}
        if is_scheduled:
            if not await self.schedule_target_confirmed(page, self.publish_date):
                screenshot = await self.save_debug_screenshot(page, "schedule_not_confirmed_before_click")
                raise TimeoutError(
                    "TikTok schedule time was not confirmed before clicking scheduled publish"
                    + (f"; target={self.publish_date.strftime('%Y-%m-%d %H:%M')}")
                    + (f"; screenshot={screenshot}" if screenshot else "")
                )
            button_box = await page.evaluate(
                """
                ({ names, min_x: minX, max_x: maxX }) => {
                    const visible = (el) => {
                        if (!el) return false;
                        const style = window.getComputedStyle(el);
                        if (style.display === "none" || style.visibility === "hidden" || style.opacity === "0") return false;
                        const rect = el.getBoundingClientRect();
                        return rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.top < window.innerHeight;
                    };
                    const textOf = (el) => (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                    const buttons = Array.from(document.querySelectorAll('button, div[role="button"]'))
                        .filter((el) => visible(el))
                        .map((el) => ({
                            el,
                            text: textOf(el),
                            rect: el.getBoundingClientRect(),
                            disabled: el.disabled || el.getAttribute("aria-disabled") === "true"
                        }))
                        .filter((item) => {
                            if (!names.includes(item.text) || item.disabled) return false;
                            const centerX = item.rect.left + item.rect.width / 2;
                            const centerY = item.rect.top + item.rect.height / 2;
                            if (centerX < minX || centerX > maxX) return false;
                            if (centerY < window.innerHeight * 0.72) return false;
                            if (item.rect.width < 120 || item.rect.height < 32) return false;
                            return true;
                        })
                        .sort((a, b) => a.rect.left - b.rect.left);
                    if (!buttons.length) return null;
                    const rect = buttons[0].rect;
                    return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2, text: buttons[0].text };
                }
                """,
                button_search,
            )
            if not button_box:
                screenshot = await self.save_debug_screenshot(page, "scheduled_publish_button_not_found")
                raise TimeoutError(
                    "TikTok scheduled publish button not found"
                    + (f"; screenshot={screenshot}" if screenshot else "")
                )
            await self.save_debug_screenshot(page, "publish_button_ready")
            tiktok_logger.info(
                f"  [-] TikTok scheduled publish button target found: {button_box.get('text')} "
                f"x={button_box['x']}, y={button_box['y']}"
            )
            await page.mouse.move(button_box["x"], button_box["y"])
            await page.wait_for_timeout(200)
            begin_publish_submission("点击 TikTok 预约发布前")
            await page.mouse.click(button_box["x"], button_box["y"])
            tiktok_logger.info(
                f"  [-] TikTok scheduled publish button clicked: {button_box.get('text')} "
                f"x={button_box['x']}, y={button_box['y']}"
            )
            return True
        button_box = await page.evaluate(
            """
            ({ names, min_x: minX, max_x: maxX }) => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === "none" || style.visibility === "hidden" || style.opacity === "0") return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.top < window.innerHeight;
                };
                const textOf = (el) => (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                const buttons = Array.from(document.querySelectorAll('button, div[role="button"]'))
                    .filter((el) => visible(el))
                    .map((el) => ({
                        el,
                        text: textOf(el),
                        rect: el.getBoundingClientRect(),
                        disabled: el.disabled || el.getAttribute("aria-disabled") === "true"
                    }))
                    .filter((item) => {
                        if (!names.includes(item.text) || item.disabled) return false;
                        const centerX = item.rect.left + item.rect.width / 2;
                        const centerY = item.rect.top + item.rect.height / 2;
                        if (centerX < minX || centerX > maxX) return false;
                        if (centerY < window.innerHeight * 0.65) return false;
                        if (item.rect.width < 120 || item.rect.height < 32) return false;
                        return true;
                    })
                    .sort((a, b) => a.rect.left - b.rect.left);
                if (!buttons.length) return false;
                const rect = buttons[0].rect;
                return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2, text: buttons[0].text };
            }
            """,
            button_search,
        )
        if not button_box:
            button_box = await page.evaluate(
                """
                ({ names, min_x: minX, max_x: maxX }) => {
                    const visible = (el) => {
                        if (!el) return false;
                        const style = window.getComputedStyle(el);
                        if (style.display === "none" || style.visibility === "hidden" || style.opacity === "0") return false;
                        const rect = el.getBoundingClientRect();
                        return rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.top < window.innerHeight;
                    };
                    const textOf = (el) => (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim();
                    const candidates = Array.from(document.querySelectorAll("button, div, span"))
                        .filter((el) => visible(el) && names.includes(textOf(el)));
                    const boxes = [];
                    for (const label of candidates) {
                        let el = label;
                        for (let depth = 0; depth < 7 && el; depth += 1, el = el.parentElement) {
                            const rect = el.getBoundingClientRect();
                            const centerX = rect.left + rect.width / 2;
                            const centerY = rect.top + rect.height / 2;
                            if (centerX < minX || centerX > maxX) continue;
                            if (centerY < window.innerHeight * 0.65) continue;
                            if (rect.width < 90 || rect.width > 260 || rect.height < 30 || rect.height > 80) continue;
                            const style = window.getComputedStyle(el);
                            const bg = style.backgroundColor || "";
                            const disabled = el.disabled || el.getAttribute("aria-disabled") === "true";
                            if (disabled) continue;
                            boxes.push({ x: centerX, y: centerY, text: textOf(label), bg, area: rect.width * rect.height });
                        }
                    }
                    if (!boxes.length) return null;
                    boxes.sort((a, b) => a.area - b.area);
                    return boxes[0];
                }
                """,
                button_search,
            )
        if not button_box:
            await self.save_debug_screenshot(page, "publish_button_not_found")
            return False
        await self.save_debug_screenshot(page, "publish_button_ready")
        await page.mouse.move(button_box["x"], button_box["y"])
        await page.wait_for_timeout(200)
        begin_publish_submission("点击 TikTok 发布前")
        await page.mouse.click(button_box["x"], button_box["y"])
        tiktok_logger.info(f"  [-] TikTok bottom-left primary publish button clicked by mouse: {button_box.get('text')}")
        return True

    async def verify_tiktok_publish_result(self, page):
        await page.wait_for_timeout(5000)
        if self.publish_date != 0:
            await self.verify_scheduled_post_visible(page)
            return
        if await self.verify_published_post_visible(page):
            return
        await self.ensure_not_saved_as_draft(page)

    async def ensure_not_saved_as_draft(self, page):
        """Reject TikTok results that landed in the draft list instead of posting/scheduling."""
        await page.wait_for_timeout(3000)
        try:
            body_text = await page.locator("body").inner_text(timeout=3000)
        except Exception:
            body_text = ""

        title = (self.title or "").strip()
        page_url = page.url.lower()
        is_draft_url = "tab=draft" in page_url
        is_content_page = "/tiktokstudio/content" in page_url
        is_upload_page = "/tiktokstudio/upload" in page_url
        draft_markers = ("草稿", "Draft")
        title_visible = bool(title and title in body_text)
        draft_visible = any(marker in body_text for marker in draft_markers)

        if is_draft_url or (is_content_page and not is_upload_page and draft_visible and title_visible):
            screenshot = await self.save_debug_screenshot(page, "saved_as_draft")
            raise RuntimeError(
                "TikTok publish did not complete: video was saved as draft"
                + (f"; title={title}" if title else "")
                + (f"; screenshot={screenshot}" if screenshot else "")
            )

    async def verify_published_post_visible(self, page):
        title = (self.title or "").strip()
        if not title:
            return False
        for _ in range(8):
            await page.goto("https://www.tiktok.com/tiktokstudio/content?tab=post", wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(5000)
            try:
                body_text = await page.locator("body").inner_text(timeout=5000)
            except Exception:
                body_text = ""
            if title in body_text:
                await self.save_debug_screenshot(page, "published_post_visible")
                tiktok_logger.info(f"  [-] TikTok published post visible: {title}")
                return True
        return False

    async def verify_scheduled_post_visible(self, page):
        title = (self.title or "").strip()
        schedule_label = self.publish_date.strftime("%-m月%-d日 %H:%M") if os.name != "nt" else f"{self.publish_date.month}月{self.publish_date.day}日 {self.publish_date.strftime('%H:%M')}"
        for _ in range(10):
            await page.goto("https://www.tiktok.com/tiktokstudio/content?tab=post", wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(6000)
            try:
                body_text = await page.locator("body").inner_text(timeout=5000)
            except Exception:
                body_text = ""
            target_time = self.publish_date.strftime("%H:%M")
            if title and title in body_text and (schedule_label in body_text or target_time in body_text):
                await self.save_debug_screenshot(page, "scheduled_post_visible")
                tiktok_logger.info(f"  [-] TikTok scheduled post visible: {title} {schedule_label}")
                return True
        screenshot = await self.save_debug_screenshot(page, "scheduled_post_missing")
        try:
            await self.ensure_not_saved_as_draft(page)
        except RuntimeError as exc:
            raise RuntimeError(
                "TikTok scheduled post not visible in Works list; draft evidence found"
                + (f"; title={title}" if title else "")
                + f"; expected_time={schedule_label}"
                + f"; draft_error={exc}"
            ) from exc
        raise RuntimeError(
            "TikTok scheduled post not visible in Works list"
            + (f"; title={title}" if title else "")
            + f"; expected_time={schedule_label}"
            + (f"; screenshot={screenshot}" if screenshot else "")
        )

    async def get_last_video_id(self, page):
        try:
            await page.wait_for_url(re.compile(r"/tiktokstudio/content"), timeout=20000)
        except Exception:
            pass

        try:
            await page.wait_for_selector('div[data-tt="components_PostTable_Container"]', timeout=20000)
        except Exception as exc:
            screenshot = await self.save_debug_screenshot(page, "content_list_missing")
            tiktok_logger.warning(f"  [-] TikTok content list not found after publish: {exc}; screenshot={screenshot}")
            return None

        video_list_locator = page.locator(
            'div[data-tt="components_PostTable_Container"] div[data-tt="components_PostInfoCell_Container"] a'
        )
        if await video_list_locator.count():
            first_video_obj = await video_list_locator.nth(0).get_attribute('href')
            match = re.search(r'(?:video|photo)/(\d+)', first_video_obj or "")
            video_id = match.group(1) if match else None
            return video_id
        return None


    async def detect_upload_status(self, page):
        post_patterns = re.compile(r"^(Post|Publish|发布)$", re.I)
        last_error = None

        for _ in range(90):
            try:
                await self.dismiss_publish_blockers(page)
                try:
                    body_text = await page.locator("body").inner_text(timeout=1000)
                except Exception:
                    body_text = ""
                if ("已上传" in body_text or "Uploaded" in body_text) and ("替换" in body_text or "Replace" in body_text):
                    tiktok_logger.info("  [-]video uploaded by page status text.")
                    return
                candidates = [
                    self.locator_base.get_by_role("button", name=post_patterns),
                    self.locator_base.locator(
                        'div.button-group > button:has-text("Post"), '
                        'div.button-group > button:has-text("Publish"), '
                        'div.button-group > button:has-text("发布"), '
                        'button:has-text("Post"), button:has-text("Publish"), button:has-text("发布")'
                    ),
                ]

                for candidate in candidates:
                    count = await candidate.count()
                    for index in range(count):
                        button = candidate.nth(index)
                        try:
                            if not await button.is_visible(timeout=500):
                                continue
                            disabled = await button.get_attribute("disabled")
                            aria_disabled = await button.get_attribute("aria-disabled")
                            if disabled is None and aria_disabled != "true":
                                tiktok_logger.info("  [-]video uploaded.")
                                return
                        except Exception as exc:
                            last_error = exc

                if await self.locator_base.locator('button[aria-label="Select file"]').count():
                    tiktok_logger.info("  [-] found some error while uploading now retry...")
                    await self.handle_upload_error(page)
                else:
                    tiktok_logger.info("  [-] video uploading...")
                    await asyncio.sleep(2)
            except Exception as exc:
                last_error = exc
                tiktok_logger.info("  [-] video uploading...")
                await asyncio.sleep(2)

        screenshot = await self.save_debug_screenshot(page, "upload_status_timeout")
        body_text = ""
        try:
            body_text = (await page.locator("body").inner_text(timeout=2000))[:1000]
        except Exception:
            pass
        raise TimeoutError(
            "TikTok upload status timeout"
            + (f"; screenshot={screenshot}" if screenshot else "")
            + (f"; last_error={last_error}" if last_error else "")
            + (f"; page_text={body_text}" if body_text else "")
        )

    async def save_debug_screenshot(self, page, name):
        try:
            debug_dir = Path(__file__).resolve().parents[2] / "debug_screenshots"
            debug_dir.mkdir(parents=True, exist_ok=True)
            path = debug_dir / f"tiktok_{name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            await page.screenshot(path=str(path), full_page=True)
            tiktok_logger.info(f"  [-] saved debug screenshot: {path}")
            return str(path)
        except Exception as exc:
            tiktok_logger.warning(f"  [-] save debug screenshot failed: {exc}")
            return None

    async def choose_base_locator(self, page):
        # await page.wait_for_selector('div.upload-container')
        if await page.locator('iframe[data-tt="Upload_index_iframe"]').count():
            self.locator_base = page.frame_locator(Tk_Locator.tk_iframe)
        else:
            self.locator_base = page.locator(Tk_Locator.default) 

    async def main(self):
        async with async_playwright() as playwright:
            return await self.upload(playwright)
