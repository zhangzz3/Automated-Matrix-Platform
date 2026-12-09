# -*- coding: utf-8 -*-
from datetime import datetime

from utils.playwright_provider import Playwright, async_playwright, Page
import os
import asyncio
import socket
import re
import time

from config.conf import LOCAL_CHROME_PATH
from utils.base_social_media import set_init_script, HEADLESS_FLAG
from myUtils.browser_context import build_context_options
from myUtils.cancellation import begin_publish_submission
from myUtils.close_guide import try_close_guide
from myUtils.cookie_persistence import save_storage_state_atomically
from utils.log import xiaohongshu_logger
from utils.runtime_paths import runtime_logs_dir

XHS_TOUR_CONTAINERS = [
    ".semi-modal",
    ".guide-modal",
    "[role='dialog']",
    ".semi-modal-content",
    ".semi-modal-body",
]

XHS_TOUR_BTNS = [
    'button:has-text("我知道了")',
    'button:has-text("知道了")',
    'button:has-text("关闭")',
    '[aria-label="关闭"]',
    '[aria-label="close"]',
]


async def dismiss_xhs_tour(page, max_attempts: int = 6):
    """尝试关闭小红书发布页/创作中心的新手引导弹窗。"""
    for _ in range(max_attempts):
        has_popup = False
        for sel in XHS_TOUR_CONTAINERS:
            loc = page.locator(sel)
            if await loc.count() > 0 and await loc.first.is_visible():
                has_popup = True
                break
        if not has_popup:
            return

        clicked = False
        for btn_sel in XHS_TOUR_BTNS:
            btn = page.locator(btn_sel)
            if await btn.count() > 0 and await btn.first.is_visible():
                try:
                    await btn.first.click()
                    clicked = True
                    await page.wait_for_timeout(300)
                    break
                except Exception:
                    continue
        if not clicked:
            break


XHS_TOUR_CONTAINERS = [
    '[role="dialog"]',
    '[aria-modal="true"]',
    '.modal-wrap',
    '.guide-dialog',
    '.tour-modal',
    '.xh-dialog',
    '.xh-guide',
    '.guide-container',
]

XHS_TOUR_BTNS = [
    'button:has-text("下一步")',
    'button:has-text("知道了")',
    'button:has-text("我知道了")',
    'button:has-text("跳过")',
    'button:has-text("完成")',
    '[aria-label="关闭"]',
]


async def dismiss_xhs_tour(page, max_attempts: int = 6):
    """尝试关闭小红书发布页的新手引导弹窗。"""
    for _ in range(max_attempts):
        has_popup = False
        for sel in XHS_TOUR_CONTAINERS:
            loc = page.locator(sel)
            if await loc.count() > 0 and await loc.first.is_visible():
                has_popup = True
                break
        if not has_popup:
            return

        clicked = False
        for btn_sel in XHS_TOUR_BTNS:
            btn = page.locator(btn_sel)
            if await btn.count() > 0 and await btn.first.is_visible():
                try:
                    await btn.first.click()
                    clicked = True
                    await page.wait_for_timeout(300)
                    break
                except Exception:
                    continue
        if not clicked:
            break


XHS_PUBLISH_URLS = [
    "https://creator.xiaohongshu.com/publish/publish?from=homepage&target=video",
    "https://creator.xiaohongshu.com/creator-micro/content/upload",
]

XHS_IMAGE_PUBLISH_URLS = [
    "https://creator.xiaohongshu.com/new/home",
    "https://creator.xiaohongshu.com/",
]

XHS_UPLOAD_INPUT_SELECTORS = [
    "div[class^='upload-content'] input[class='upload-input']",
    "input.upload-input",
    "input[type='file']",
]

XHS_IMAGE_UPLOAD_INPUT_SELECTORS = [
    "input[type='file'][accept*='image']",
    "input[accept*='image']",
    "input.upload-input[accept*='image']",
]

XHS_UPLOAD_READY_SELECTORS = [
    'button:has-text("重新上传")',
    'div:has-text("上传成功")',
    'input[placeholder*="填写标题"]',
    'input[placeholder*="请输入标题"]',
    ".title-container input",
    ".ql-editor",
    "div[contenteditable='true']",
]

XHS_IMAGE_UPLOAD_READY_SELECTORS = [
    'button:has-text("重新上传")',
    'div:has-text("上传成功")',
    'input[placeholder*="填写标题"]',
    'input[placeholder*="请输入标题"]',
    ".title-container input",
    ".ql-editor",
    "div[contenteditable='true']",
    '[data-placeholder*="正文"]',
    '[data-placeholder*="描述"]',
]

XHS_UPLOAD_ERROR_TEXTS = [
    "上传失败",
    "上传出错",
    "视频处理失败",
    "文件格式不支持",
]

XHS_PUBLISH_SUCCESS_TEXTS = [
    "发布成功",
    "提交成功",
    "已发布",
    "审核中",
]

XHS_PUBLISH_ERROR_TEXTS = [
    "发布失败",
    "上传失败",
    "验证码",
    "滑块",
    "风险验证",
    "请稍后再试",
]

XHS_PAGE_BLOCK_TEXTS = [
    "你访问的页面不见了",
    "返回上一页",
    "登录后可发布",
    "登录后查看",
]

XHS_VIDEO_ENTRY_SELECTORS = [
    'text=发布视频笔记',
    'text=上传视频',
    'div.publish-card:has-text("发布视频")',
    'button:has-text("发布视频")',
    '[role="button"]:has-text("发布视频")',
]

XHS_LOCAL_PROXY_CANDIDATES = [
    ("127.0.0.1", 7890),
    ("127.0.0.1", 7897),
    ("127.0.0.1", 10808),
    ("127.0.0.1", 10809),
]


def _normalize_proxy(proxy):
    if not proxy:
        return None
    if isinstance(proxy, dict):
        return proxy if proxy.get("server") else None
    proxy_text = str(proxy).strip()
    if not proxy_text:
        return None
    if "://" not in proxy_text:
        proxy_text = f"http://{proxy_text}"
    return {"server": proxy_text}


def detect_xhs_proxy():
    """小红书创作者中心在部分网络下直连会断开，优先复用本机代理。"""
    for env_name in ("XHS_PROXY_SERVER", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
        proxy = _normalize_proxy(os.getenv(env_name))
        if proxy:
            return proxy

    for host, port in XHS_LOCAL_PROXY_CANDIDATES:
        try:
            with socket.create_connection((host, port), timeout=0.3):
                return {"server": f"http://{host}:{port}"}
        except OSError:
            continue
    return None


async def open_xhs_publish_page(page):
    """打开小红书视频发布页；优先从创作首页点击真实入口，避免硬编码路由失效。"""
    last_error = None
    try:
        xiaohongshu_logger.info("[-] 正在进入小红书创作服务平台首页...")
        await page.goto("https://creator.xiaohongshu.com/", wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(1500)
        await dismiss_xhs_tour(page)
        body_text = await get_xhs_body_text(page)
        if any(text in body_text for text in XHS_PAGE_BLOCK_TEXTS):
            await dump_xhs_debug(page, "xhs_home_unavailable")
            raise RuntimeError("小红书创作首页不可用或账号未进入创作者后台")

        deadline = asyncio.get_running_loop().time() + 10
        while asyncio.get_running_loop().time() < deadline:
            for selector in XHS_VIDEO_ENTRY_SELECTORS:
                try:
                    entry = page.locator(selector).first
                    if await entry.count() > 0 and await entry.is_visible(timeout=800):
                        xiaohongshu_logger.info(f"[-] 正在点击小红书视频发布入口: {selector}")
                        await entry.click(timeout=5000, force=True)
                        try:
                            await page.wait_for_load_state("domcontentloaded", timeout=8000)
                        except Exception:
                            pass
                        await page.wait_for_timeout(2000)
                        await dismiss_xhs_tour(page)
                        await page.wait_for_selector(
                            ",".join(XHS_UPLOAD_INPUT_SELECTORS),
                            state="attached",
                            timeout=30000,
                        )
                        xiaohongshu_logger.info(f"[+] 小红书视频发布页已就绪: {page.url}")
                        return page.url
                except Exception as exc:
                    last_error = exc
                    xiaohongshu_logger.warning(f"[!] 小红书视频发布入口点击失败: {selector}，原因: {exc}")
            await page.wait_for_timeout(500)
    except Exception as exc:
        xiaohongshu_logger.warning(f"[!] 小红书首页预热失败，将继续尝试发布页: {exc}")

    for url in XHS_PUBLISH_URLS:
        try:
            xiaohongshu_logger.info(f"[-] 正在打开小红书发布页: {url}")
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                await page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass
            await dismiss_xhs_tour(page)
            body_text = await get_xhs_body_text(page)
            if any(text in body_text for text in XHS_PAGE_BLOCK_TEXTS):
                await dump_xhs_debug(page, "xhs_publish_page_unavailable")
                raise RuntimeError("小红书发布页入口不可用，当前页面返回不存在或未授权提示")
            await page.wait_for_selector(
                ",".join(XHS_UPLOAD_INPUT_SELECTORS),
                state="attached",
                timeout=15000,
            )
            xiaohongshu_logger.info(f"[+] 小红书发布页已就绪: {url}")
            return url
        except Exception as exc:
            last_error = exc
            xiaohongshu_logger.warning(f"[!] 小红书发布页打开失败，尝试下一个入口: {url}，原因: {exc}")
            await page.wait_for_timeout(1500)

    await dump_xhs_debug(page, "xhs_publish_page_no_upload_input")
    raise last_error


async def switch_xhs_image_tab(page) -> bool:
    """在通用发布页中切换到图文/笔记发布入口。"""
    tab_texts = ["发布图文笔记", "发布图文", "图文", "笔记", "上传图文", "上传图片"]
    for text in tab_texts:
        try:
            locator = page.get_by_text(text, exact=True).first
            if await locator.count() > 0 and await locator.is_visible(timeout=1000):
                await locator.click(timeout=3000, force=True)
                await page.wait_for_timeout(1000)
                return True
        except Exception:
            continue

    try:
        return await page.evaluate(
            """
            () => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
                };
                const patterns = [/发布图文笔记/, /发布图文/, /^图文$/, /笔记/, /上传图文/, /上传图片/];
                const nodes = Array.from(document.querySelectorAll('button, div, span, a, label'))
                    .filter((el) => visible(el) && patterns.some((p) => p.test((el.innerText || el.textContent || '').trim())));
                for (const node of nodes) {
                    const target = node.closest('button,a,label,[role="tab"]') || node;
                    target.scrollIntoView({block: 'center', inline: 'nearest'});
                    target.click();
                    return true;
                }
                return false;
            }
            """
        )
    except Exception:
        return False


async def wait_xhs_image_upload_input(page, timeout_ms: int = 30000) -> bool:
    """等待图文发布页出现图片上传 input，避免误停在视频上传或 404 页面。"""
    deadline = asyncio.get_event_loop().time() + timeout_ms / 1000
    last_detail = ""
    while asyncio.get_event_loop().time() < deadline:
        for selector in XHS_IMAGE_UPLOAD_INPUT_SELECTORS:
            try:
                upload_input = page.locator(selector).first
                if await upload_input.count() > 0:
                    return True
            except Exception:
                continue

        try:
            detail = await page.evaluate(
                """
                () => Array.from(document.querySelectorAll("input[type='file']"))
                    .map((el, idx) => {
                        const accept = (el.getAttribute("accept") || "").toLowerCase();
                        const multiple = el.hasAttribute("multiple");
                        return { idx, accept, multiple };
                    })
                """
            )
            last_detail = str(detail)
            for item in detail:
                accept = (item.get("accept") or "").lower()
                is_video_only = any(ext in accept for ext in [".mp4", ".mov", ".flv", ".mkv", ".mpeg", ".ts"])
                is_image_input = (
                    "image" in accept
                    or ".jpg" in accept
                    or ".jpeg" in accept
                    or ".png" in accept
                    or ".webp" in accept
                    or ".gif" in accept
                )
                if is_image_input and not is_video_only:
                    return True
        except Exception as exc:
            last_detail = str(exc)

        await page.wait_for_timeout(1000)

    xiaohongshu_logger.warning(f"[!] 小红书图文上传控件等待超时，页面 input 信息: {last_detail}")
    return False


async def open_xhs_image_publish_page(page):
    """打开小红书图文发布页。"""
    last_error = None
    for url in XHS_IMAGE_PUBLISH_URLS:
        try:
            xiaohongshu_logger.info(f"[-] 正在打开小红书创作首页并进入图文入口: {url}")
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                await page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass
            await dismiss_xhs_tour(page)
            await switch_xhs_image_tab(page)
            body_text = await get_xhs_body_text(page)
            if any(text in body_text for text in XHS_PAGE_BLOCK_TEXTS):
                await dump_xhs_debug(page, "xhs_image_publish_page_unavailable")
                raise RuntimeError("小红书创作首页不可用或账号未进入创作者后台，请重新扫码绑定小红书账号后再发布")

            clicked = await switch_xhs_image_tab(page)
            if clicked:
                xiaohongshu_logger.info("[+] 已点击小红书图文发布入口")
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=5000)
                except Exception:
                    pass
                await page.wait_for_timeout(2000)
                await dismiss_xhs_tour(page)

            body_text = await get_xhs_body_text(page)
            if any(text in body_text for text in XHS_PAGE_BLOCK_TEXTS):
                await dump_xhs_debug(page, "xhs_image_publish_page_unavailable")
                raise RuntimeError("小红书图文发布页不可用，当前页面返回了不存在或未授权提示")

            if not await wait_xhs_image_upload_input(page, timeout_ms=30000):
                await dump_xhs_debug(page, "xhs_image_publish_page_no_upload_input")
                raise RuntimeError("小红书图文发布入口已打开，但未找到图片上传控件，请检查账号权限或页面是否改版")

            xiaohongshu_logger.info(f"[+] 小红书图文发布页已就绪: {page.url}")
            return url
        except Exception as exc:
            last_error = exc
            xiaohongshu_logger.warning(f"[!] 小红书图文发布页打开失败，尝试下一个入口: {url}，原因: {exc}")
            await page.wait_for_timeout(1500)

    await dump_xhs_debug(page, "xhs_image_publish_page_no_upload_input")
    raise last_error


async def set_xhs_video_file(page, file_path: str):
    """兼容小红书新旧发布页的视频上传 input。"""
    last_error = None
    for selector in XHS_UPLOAD_INPUT_SELECTORS:
        try:
            upload_input = page.locator(selector).first
            await upload_input.wait_for(state="attached", timeout=10000)
            await upload_input.set_input_files(file_path)
            xiaohongshu_logger.info(f"[+] 已选择视频文件，选择器: {selector}")
            return selector
        except Exception as exc:
            last_error = exc
            xiaohongshu_logger.debug(f"[-] 视频上传选择器不可用 {selector}: {exc}")

    raise last_error


async def set_xhs_image_files(page, image_paths):
    """兼容小红书新旧发布页的图片上传 input。"""
    last_error = None
    for selector in XHS_IMAGE_UPLOAD_INPUT_SELECTORS:
        try:
            upload_input = page.locator(selector).first
            await upload_input.wait_for(state="attached", timeout=10000)
            await upload_input.set_input_files(image_paths)
            xiaohongshu_logger.info(f"[+] 已选择 {len(image_paths)} 张图片，选择器: {selector}")
            return selector
        except Exception as exc:
            last_error = exc
            xiaohongshu_logger.debug(f"[-] 图片上传选择器不可用 {selector}: {exc}")

    file_inputs = page.locator("input[type='file']")
    input_count = await file_inputs.count()
    diagnostics = []
    for index in range(input_count):
        upload_input = file_inputs.nth(index)
        try:
            accept = (await upload_input.get_attribute("accept")) or ""
            multiple = await upload_input.get_attribute("multiple")
            diagnostics.append(f"#{index + 1} accept={accept or '-'} multiple={multiple is not None}")

            accept_lower = accept.lower()
            is_image_input = (
                "image" in accept_lower
                or ".jpg" in accept_lower
                or ".jpeg" in accept_lower
                or ".png" in accept_lower
                or ".webp" in accept_lower
                or ".gif" in accept_lower
            )
            if not is_image_input:
                continue
            if len(image_paths) > 1 and multiple is None:
                continue

            await upload_input.set_input_files(image_paths)
            xiaohongshu_logger.info(
                f"[+] 已选择 {len(image_paths)} 张图片，选择器: input[type='file'] 第 {index + 1} 个"
            )
            return f"input[type='file']#{index + 1}"
        except Exception as exc:
            last_error = exc
            xiaohongshu_logger.debug(f"[-] 图片上传 input 第 {index + 1} 个不可用: {exc}")

    detail = "；".join(diagnostics) if diagnostics else "未发现文件上传 input"
    raise RuntimeError(
        "小红书图文发布未找到图片上传入口，当前页面可能仍停留在视频上传入口。"
        f"页面上传入口: {detail}"
    ) from last_error


async def dump_xhs_debug(page, prefix: str):
    """保存小红书发布页现场，方便定位平台页面变化。"""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = str(runtime_logs_dir() / f"{prefix}_{timestamp}")
    try:
        await page.screenshot(path=f"{base}.png", full_page=True)
    except Exception as exc:
        xiaohongshu_logger.warning(f"[!] 保存小红书截图失败: {exc}")
    try:
        with open(f"{base}.html", "w", encoding="utf-8") as f:
            f.write(await page.content())
    except Exception as exc:
        xiaohongshu_logger.warning(f"[!] 保存小红书页面 HTML 失败: {exc}")


async def get_xhs_body_text(page) -> str:
    try:
        return await page.locator("body").inner_text(timeout=2000)
    except Exception:
        return ""


async def wait_xhs_image_upload_ready(page, timeout_ms: int = 180000):
    """等待图片选择后进入可编辑/可发布状态。"""
    deadline = asyncio.get_event_loop().time() + timeout_ms / 1000
    last_log_at = 0

    while asyncio.get_event_loop().time() < deadline:
        body_text = await get_xhs_body_text(page)
        if any(text in body_text for text in XHS_UPLOAD_ERROR_TEXTS):
            await dump_xhs_debug(page, "xhs_image_upload_error")
            raise RuntimeError("小红书图片上传失败")

        for selector in XHS_IMAGE_UPLOAD_READY_SELECTORS:
            try:
                locator = page.locator(selector).first
                if await locator.count() > 0 and await locator.is_visible():
                    xiaohongshu_logger.info(f"[+] 小红书图文上传阶段已进入可编辑状态: {selector}")
                    return
            except Exception:
                continue

        now = asyncio.get_event_loop().time()
        if now - last_log_at >= 10:
            xiaohongshu_logger.info("[-] 小红书图片上传处理中，继续等待...")
            last_log_at = now
        await page.wait_for_timeout(1500)

    await dump_xhs_debug(page, "xhs_image_upload_timeout")
    raise TimeoutError("小红书图片上传等待超时")


async def wait_xhs_upload_ready(page, timeout_ms: int = 180000):
    """等待视频选择后进入可编辑/可发布状态，避免旧 DOM 判断导致无限运行中。"""
    deadline = asyncio.get_event_loop().time() + timeout_ms / 1000
    last_log_at = 0

    while asyncio.get_event_loop().time() < deadline:
        body_text = await get_xhs_body_text(page)
        if any(text in body_text for text in XHS_UPLOAD_ERROR_TEXTS):
            await dump_xhs_debug(page, "xhs_upload_error")
            raise RuntimeError("小红书视频上传失败")

        for selector in XHS_UPLOAD_READY_SELECTORS:
            try:
                locator = page.locator(selector).first
                if await locator.count() > 0 and await locator.is_visible():
                    xiaohongshu_logger.info(f"[+] 小红书上传阶段已进入可编辑状态: {selector}")
                    return
            except Exception:
                continue

        now = asyncio.get_event_loop().time()
        if now - last_log_at >= 10:
            xiaohongshu_logger.info("[-] 小红书视频上传处理中，继续等待...")
            last_log_at = now
        await page.wait_for_timeout(1500)

    await dump_xhs_debug(page, "xhs_upload_timeout")
    raise TimeoutError("小红书视频上传等待超时")


async def wait_xhs_publish_button(page, selectors, timeout_ms: int = 180000):
    deadline = asyncio.get_event_loop().time() + timeout_ms / 1000
    last_log_at = 0

    while asyncio.get_event_loop().time() < deadline:
        body_text = await get_xhs_body_text(page)
        if any(text in body_text for text in XHS_PUBLISH_ERROR_TEXTS):
            await dump_xhs_debug(page, "xhs_before_publish_error")
            raise RuntimeError("小红书发布前检测到平台错误或验证提示")

        for selector in selectors:
            try:
                expected_text = "定时发布" if "定时发布" in selector else "发布"
                locator_group = page.locator(selector)
                count = await locator_group.count()
                for index in range(count):
                    locator = locator_group.nth(index)
                    if not await locator.is_visible() or await locator.is_disabled():
                        continue

                    button_text = "".join((await locator.inner_text(timeout=1000)).split())
                    if button_text != expected_text:
                        continue

                    box = await locator.bounding_box()
                    if not box or box.get("x", 0) < 250:
                        continue

                    return selector, locator
            except Exception:
                continue

        now = asyncio.get_event_loop().time()
        if now - last_log_at >= 10:
            xiaohongshu_logger.info("[-] 小红书发布按钮暂不可用，继续等待上传/表单校验完成...")
            last_log_at = now
        await page.wait_for_timeout(1500)

    await dump_xhs_debug(page, "xhs_publish_button_timeout")
    raise TimeoutError("小红书发布按钮等待超时")


async def wait_xhs_publish_result(page, timeout_ms: int = 180000):
    deadline = asyncio.get_event_loop().time() + timeout_ms / 1000
    last_log_at = 0

    while asyncio.get_event_loop().time() < deadline:
        current_url = page.url
        if "/publish/success" in current_url:
            xiaohongshu_logger.success("  [-]视频发布成功")
            return

        body_text = await get_xhs_body_text(page)
        if any(text in body_text for text in XHS_PUBLISH_SUCCESS_TEXTS):
            xiaohongshu_logger.success("  [-]视频发布成功")
            return
        if any(text in body_text for text in XHS_PUBLISH_ERROR_TEXTS):
            await dump_xhs_debug(page, "xhs_publish_result_error")
            raise RuntimeError("小红书发布失败或触发平台验证")

        now = asyncio.get_event_loop().time()
        if now - last_log_at >= 10:
            xiaohongshu_logger.info("  [-] 等待发布完成中...")
            last_log_at = now
        await page.wait_for_timeout(1500)

    await dump_xhs_debug(page, "xhs_publish_result_timeout")
    raise TimeoutError("小红书发布结果等待超时")


async def cookie_auth(account_file):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=HEADLESS_FLAG)
        context = await browser.new_context(**build_context_options(storage_state=account_file))
        # 创建一个新的页面
        page = await context.new_page()
        # 访问指定的 URL
        await page.goto("https://creator.xiaohongshu.com/creator-micro/content/upload")
        try:
            await try_close_guide(page, "xiaohongshu")
        except Exception:
            pass
        try:
            await page.wait_for_url("https://creator.xiaohongshu.com/creator-micro/content/upload", timeout=5000)
        except:
            print("[+] 等待5秒 cookie 失效")
            await context.close()
            await browser.close()
            return False
        # 2024.06.17 抖音创作者中心改版
        if await page.get_by_text('手机号登录').count() or await page.get_by_text('扫码登录').count():
            print("[+] 等待5秒 cookie 失效")
            return False
        else:
            print("[+] cookie 有效")
            return True


async def xiaohongshu_setup(account_file, handle=False):
    if not os.path.exists(account_file) or not await cookie_auth(account_file):
        if not handle:
            # Todo alert message
            return False
        xiaohongshu_logger.info('[+] cookie文件不存在或已失效，即将自动打开浏览器，请扫码登录，登陆后会自动生成cookie文件')
        await xiaohongshu_cookie_gen(account_file)
    return True


async def xiaohongshu_cookie_gen(account_file):
    async with async_playwright() as playwright:
        options = {
            'headless': HEADLESS_FLAG
        }
        # Make sure to run headed.
        browser = await playwright.chromium.launch(**options)
        # Setup context however you like.
        context = await browser.new_context(**build_context_options())  # Pass any options
        context = await set_init_script(context)
        # Pause the page, and start recording manually.
        page = await context.new_page()
        await page.goto("https://creator.xiaohongshu.com/")
        await page.pause()
        # 点击调试器的继续后，预热创作者中心和小红书主站两个域名再保存。
        # 小红书搜索/浏览在 www.xiaohongshu.com，发布在 creator.xiaohongshu.com；
        # 两边都访问一次能把 cookie 与 localStorage origin 一起写入 storage_state。
        for url in [
            "https://creator.xiaohongshu.com/",
            "https://www.xiaohongshu.com",
            "https://creator.xiaohongshu.com/",
        ]:
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                await page.wait_for_timeout(2500)
            except Exception as exc:
                xiaohongshu_logger.warning(f"[!] 小红书登录态预热失败: {url}，原因: {exc}")
        # 保存cookie
        await save_storage_state_atomically(context, account_file)


class XiaoHongShuVideo(object):
    def __init__(self, title, file_path, tags, publish_date: datetime, account_file, thumbnail_path=None, proxy=None, description="", disable_proxy=True):
        self.title = title  # 视频标题
        self.file_path = file_path
        self.tags = tags
        self.publish_date = publish_date
        self.account_file = account_file
        self.date_format = '%Y年%m月%d日 %H:%M'
        self.local_executable_path = LOCAL_CHROME_PATH
        self.thumbnail_path = thumbnail_path
        self.proxy = proxy
        self.description = description or ""
        self.disable_proxy = bool(disable_proxy)

    def _clean_video_description(self) -> str:
        value = str(self.description or "").strip()
        title_value = str(self.title or "").strip()
        if title_value:
            while value.startswith(title_value):
                value = value[len(title_value):].lstrip(" \t\r\n")
        for tag in self.tags or []:
            tag_value = str(tag).strip().lstrip("#")
            if tag_value:
                value = re.sub(
                    rf"(?<!\S)#{re.escape(tag_value)}(?=\s|$)",
                    " ",
                    value,
                    flags=re.IGNORECASE,
                )
        return re.sub(r"[ \t]+", " ", value).strip()

    async def _click_first_video_topic_suggestion(self, page: Page, timeout_ms: int = 3000) -> bool:
        selectors = (
            ".suggestion",
            "[class*='suggestion']",
            "[data-decoration-id]",
            "[role='listbox'] [role='option']",
            "[role='option']",
        )
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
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

    async def _confirm_topic(self, page: Page, tag: str, timeout_ms: int = 1200) -> str:
        """Confirm a typed XHS topic; the editor accepts Enter after #topic."""
        await page.wait_for_timeout(350)
        if await self._click_first_video_topic_suggestion(page, timeout_ms=timeout_ms):
            return "suggestion"
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(350)
        xiaohongshu_logger.info(f"  [-] 标签 #{tag} 未检测到可点联想，已按 Enter 确认")
        return "enter"

    async def set_schedule_time_xiaohongshu(self, page, publish_date):
        xiaohongshu_logger.info("  [-] 正在设置定时发布时间...")
        xiaohongshu_logger.info(f"publish_date: {publish_date}")

        await dismiss_xhs_tour(page)
        schedule_clicked = False
        schedule_selectors = [
            ".post-time-wrapper .d-switch",
            ".post-time-wrapper .d-switch-simulator",
            ".post-time-wrapper input[type='checkbox']",
            ".post-time-wrapper .custom-switch-switch",
            ".post-time-wrapper .custom-switch-card",
            "label:has-text('定时发布')",
            "label:has-text('定时')",
            "[role='radio']:has-text('定时发布')",
            "[role='radio']:has-text('定时')",
            ".semi-radio:has-text('定时发布')",
            ".semi-radio:has-text('定时')",
            ".el-radio:has-text('定时发布')",
            ".el-radio:has-text('定时')",
            "text=定时发布",
        ]
        last_error = None
        for selector in schedule_selectors:
            try:
                locator = page.locator(selector).first
                if await locator.count() > 0 and await locator.is_visible(timeout=1000):
                    class_name = await locator.get_attribute("class")
                    if class_name and "checked" in class_name and "unchecked" not in class_name:
                        schedule_clicked = True
                        xiaohongshu_logger.info(f"  [+] 小红书定时发布已开启，选择器: {selector}")
                        break
                    await locator.click(timeout=3000, force=True)
                    schedule_clicked = True
                    xiaohongshu_logger.info(f"  [+] 已选择小红书定时发布，选择器: {selector}")
                    break
            except Exception as exc:
                last_error = exc

        if not schedule_clicked:
            try:
                schedule_clicked = await page.evaluate(
                    """
                    () => {
                        const visible = (el) => {
                            if (!el) return false;
                            const style = window.getComputedStyle(el);
                            const rect = el.getBoundingClientRect();
                            return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
                        };
                        const nodes = Array.from(document.querySelectorAll('label, [role="radio"], .semi-radio, .el-radio, div, span'))
                            .filter((el) => visible(el) && /定时发布|定时/.test((el.innerText || el.textContent || '').trim()));
                        for (const node of nodes) {
                            let target = node.closest('label,[role="radio"],.semi-radio,.el-radio') || node;
                            target.scrollIntoView({block: 'center', inline: 'nearest'});
                            target.click();
                            return true;
                        }
                        return false;
                    }
                    """
                )
                if schedule_clicked:
                    xiaohongshu_logger.info("  [+] 已通过页面文本兜底选择小红书定时发布")
            except Exception as exc:
                last_error = exc

        if not schedule_clicked:
            await dump_xhs_debug(page, "xhs_schedule_option_missing")
            raise TimeoutError(f"小红书定时发布选项未找到或不可点击: {last_error}")

        await page.wait_for_timeout(1500)
        publish_date_hour = publish_date.strftime("%Y-%m-%d %H:%M")
        xiaohongshu_logger.info(f"publish_date_hour: {publish_date_hour}")

        date_selectors = [
            ".post-time-wrapper input[type='text']",
            ".post-time-wrapper .d-text",
            ".post-time-wrapper .d-input input",
            ".post-time-wrapper [contenteditable='true']",
            '.el-input__inner[placeholder="选择日期和时间"]',
            'input[placeholder="选择日期和时间"]',
            'input[placeholder*="日期"]',
            'input[placeholder*="时间"]',
            '.semi-datepicker input',
            '.el-date-editor input',
        ]
        date_filled = False
        for _ in range(8):
            for selector in date_selectors:
                try:
                    date_input = page.locator(selector).first
                    if await date_input.count() > 0 and await date_input.is_visible(timeout=500):
                        await date_input.click(timeout=3000, force=True)
                        await page.keyboard.press("Control+A")
                        await page.keyboard.type(str(publish_date_hour))
                        await page.keyboard.press("Enter")
                        date_filled = True
                        xiaohongshu_logger.info(f"  [+] 已填写小红书定时时间，选择器: {selector}")
                        break
                except Exception as exc:
                    last_error = exc
            if date_filled:
                break

            try:
                switched = await page.evaluate(
                    """
                    () => {
                        const wrap = document.querySelector('.post-time-wrapper');
                        if (!wrap) return false;
                        const checked = wrap.querySelector('.checked, input[type="checkbox"]:checked');
                        const input = wrap.querySelector('input[type="text"], [contenteditable="true"]');
                        if (checked && input) return true;
                        const target = wrap.querySelector('.d-switch, .d-switch-simulator, .custom-switch-switch, input[type="checkbox"]');
                        if (!target) return false;
                        target.scrollIntoView({block: 'center', inline: 'nearest'});
                        target.click();
                        return true;
                    }
                    """
                )
                if switched:
                    xiaohongshu_logger.info("  [-] 已再次尝试开启小红书定时发布开关")
            except Exception as exc:
                last_error = exc
            await page.wait_for_timeout(1000)

        if not date_filled:
            await dump_xhs_debug(page, "xhs_schedule_datetime_missing")
            raise TimeoutError(f"小红书定时时间输入框未找到或不可填写: {last_error}")

        await page.wait_for_timeout(1000)

    async def handle_upload_error(self, page):
        xiaohongshu_logger.info('视频出错了，重新上传中')
        await page.locator('div.progress-div [class^="upload-btn-input"]').set_input_files(self.file_path)

    async def upload(self, playwright: Playwright) -> None:
        # 使用 Chromium 浏览器启动一个浏览器实例
        launch_kwargs = {
            "headless": HEADLESS_FLAG
        }
        if self.local_executable_path:
            launch_kwargs["executable_path"] = self.local_executable_path
        
        proxy_config = _normalize_proxy(self.proxy)
        if self.disable_proxy and not self.proxy:
            launch_kwargs["env"] = {
                str(name): str(value)
                for name, value in os.environ.items()
                if str(name).lower() not in {"http_proxy", "https_proxy", "all_proxy"}
            }
            launch_kwargs.setdefault("args", []).extend(["--no-proxy-server", "--proxy-bypass-list=*"])
        if proxy_config:
            launch_kwargs["proxy"] = proxy_config
            xiaohongshu_logger.info(f"Using Proxy: {proxy_config.get('server')}")

        browser = await playwright.chromium.launch(**launch_kwargs)
        # 创建一个浏览器上下文，使用指定的 cookie 文件
        context = await browser.new_context(
            **build_context_options(
                viewport={"width": 1600, "height": 900},
                storage_state=f"{self.account_file}"
            )
        )

        # 创建一个新的页面
        page = await context.new_page()
        await open_xhs_publish_page(page)
        await dismiss_xhs_tour(page)
        xiaohongshu_logger.info(f'[+]正在上传-------{self.title}.mp4')
        await set_xhs_video_file(page, self.file_path)
        await wait_xhs_upload_ready(page)

        # 填充标题和话题
        # 检查是否存在包含输入框的元素
        # 这里为了避免页面变化，故使用相对位置定位：作品标题父级右侧第一个元素的input子元素
        await asyncio.sleep(1)
        xiaohongshu_logger.info(f'  [-] 正在填充标题和话题...')

        # 尝试多种标题输入框定位方式
        title_filled = False
        title_selectors = [
            'div.plugin.title-container input.d-text',
            'input[placeholder*="填写标题"]',
            'input[placeholder*="请输入标题"]',
            '.title-container input',
            '.c-input_inner',
        ]

        for selector in title_selectors:
            try:
                title_container = page.locator(selector).first
                if await title_container.count() > 0 and await title_container.is_visible():
                    await title_container.fill(self.title[:30])
                    xiaohongshu_logger.info(f'  [+] 使用选择器 {selector} 成功填充标题')
                    title_filled = True
                    break
            except Exception as e:
                xiaohongshu_logger.debug(f'  [-] 选择器 {selector} 失败: {str(e)}')
                continue

        if not title_filled:
            xiaohongshu_logger.warning('  [-] 所有标题选择器失败，尝试备用方案')
            try:
                titlecontainer = page.locator(".notranslate").first
                await titlecontainer.click()
                await page.keyboard.press("Control+KeyA")
                await page.keyboard.press("Delete")
                await page.keyboard.type(self.title[:30])
                await page.keyboard.press("Enter")
                xiaohongshu_logger.info('  [+] 使用备用方案成功填充标题')
            except Exception as e:
                xiaohongshu_logger.error(f'  [-] 标题填充完全失败: {str(e)}')

        # 填写内容和标签 - 尝试多种定位方式
        await asyncio.sleep(1)
        content_filled = False
        content_selectors = [
            ".ql-editor",
            "div[contenteditable='true']",
            ".publish-editor .ql-editor",
            "div.ql-container .ql-editor",
            "[data-placeholder]",
        ]

        for selector in content_selectors:
            try:
                content_box = page.locator(selector).first
                if await content_box.count() > 0 and await content_box.is_visible():
                    # 点击激活编辑器
                    await content_box.click()
                    await asyncio.sleep(0.3)

                    await page.keyboard.press("Control+A")
                    await page.keyboard.press("Backspace")
                    description_value = self._clean_video_description()
                    if description_value:
                        await page.keyboard.insert_text(description_value)
                        await page.keyboard.press("End")
                        await page.keyboard.press("Enter")

                    # 填写标签 - 小红书标签流程：
                    # 1. 输入 #标签 → 触发 API 获取推荐
                    # 2. 点击推荐列表第一条 → 转换为正式话题
                    for index, tag in enumerate(self.tags, start=1):
                        xiaohongshu_logger.info(f'  [-] 正在添加标签 {index}/{len(self.tags)}: #{tag}')

                        tag_text = str(tag).strip().lstrip("#")
                        await page.keyboard.insert_text("#" + tag_text)
                        confirm_method = await self._confirm_topic(page, tag_text)
                        await page.keyboard.press("End")
                        await page.keyboard.press("Space")
                        await asyncio.sleep(0.2)
                        xiaohongshu_logger.info(f"  [-] 已确认标签 #{tag_text}: {confirm_method}")

                        # 验证标签是否成功转换为链接
                        try:
                            topic_link = await page.locator('a.tiptap-topic').count()
                            if topic_link >= index:
                                xiaohongshu_logger.success(f'  [✓] 标签 #{tag} 已成功转换为话题链接')
                            else:
                                xiaohongshu_logger.warning(f'  [!] 标签 #{tag} 可能未正确转换')
                        except Exception:
                            pass

                    xiaohongshu_logger.info(
                        f'  [+] 使用选择器 {selector} 成功填写文案并添加{len(self.tags)}个话题'
                    )
                    content_filled = True
                    break
            except Exception as e:
                if "未出现可应用的话题联想" in str(e):
                    raise
                xiaohongshu_logger.debug(f'  [-] 内容选择器 {selector} 失败: {str(e)}')
                continue

        if not content_filled:
            xiaohongshu_logger.error('  [-] 所有内容选择器失败，标签未能添加')
            await dump_xhs_debug(page, "xhs_video_caption_fill_failed")
            raise RuntimeError("小红书视频文案/标签填写失败，已停止发布")

        # while True:
        #     # 判断重新上传按钮是否存在，如果不存在，代表视频正在上传，则等待
        #     try:
        #         #  新版：定位重新上传
        #         number = await page.locator('[class^="long-card"] div:has-text("重新上传")').count()
        #         if number > 0:
        #             xiaohongshu_logger.success("  [-]视频上传完毕")
        #             break
        #         else:
        #             xiaohongshu_logger.info("  [-] 正在上传视频中...")
        #             await asyncio.sleep(2)

        #             if await page.locator('div.progress-div > div:has-text("上传失败")').count():
        #                 xiaohongshu_logger.error("  [-] 发现上传出错了... 准备重试")
        #                 await self.handle_upload_error(page)
        #     except:
        #         xiaohongshu_logger.info("  [-] 正在上传视频中...")
        #         await asyncio.sleep(2)
        
        # 上传视频封面
        await self.set_thumbnail(page, self.thumbnail_path)

        # 更换可见元素
        # await self.set_location(page, "青岛市")

        # # 頭條/西瓜
        # third_part_element = '[class^="info"] > [class^="first-part"] div div.semi-switch'
        # # 定位是否有第三方平台
        # if await page.locator(third_part_element).count():
        #     # 检测是否是已选中状态
        #     if 'semi-switch-checked' not in await page.eval_on_selector(third_part_element, 'div => div.className'):
        #         await page.locator(third_part_element).locator('input.semi-switch-native-control').click()

        if self.publish_date != 0:
            await self.set_schedule_time_xiaohongshu(page, self.publish_date)

        # 判断视频是否发布成功
        xiaohongshu_logger.info("  [-] 准备点击发布按钮...")
        await asyncio.sleep(1)  # 减少延迟：2秒 → 1秒

        # 尝试多种发布按钮定位方式
        publish_clicked = False
        if self.publish_date != 0:
            publish_button_selectors = [
                'button:has-text("定时发布")',
                'button.publish-btn:has-text("定时发布")',
                '.publish-footer button:has-text("定时发布")',
                'button[type="button"]:has-text("定时发布")',
            ]
        else:
            publish_button_selectors = [
                'button:has-text("发布")',
                'button.publish-btn:has-text("发布")',
                '.publish-footer button:has-text("发布")',
                'button[type="button"]:has-text("发布")',
                '.footer-btn button:has-text("发布")',
            ]

        selector, publish_btn = await wait_xhs_publish_button(page, publish_button_selectors)
        xiaohongshu_logger.info(f'  [+] 找到发布按钮，选择器: {selector}')
        begin_publish_submission("点击小红书视频发布前")
        await publish_btn.click()
        publish_clicked = True
        xiaohongshu_logger.info('  [+] 已点击发布按钮')

        if not publish_clicked:
            xiaohongshu_logger.error('  [-] 所有发布按钮选择器失败，保存当前页面状态')
            await dump_xhs_debug(page, "xhs_publish_fail")
            raise RuntimeError("小红书发布按钮不可点击")

        await wait_xhs_publish_result(page)

        await save_storage_state_atomically(context, self.account_file)
        xiaohongshu_logger.success('  [-]cookie更新完毕！')
        await asyncio.sleep(0.5)  # 减少延迟：2秒 → 0.5秒
        # 关闭浏览器上下文和浏览器实例
        await context.close()
        await browser.close()

    async def set_thumbnail(self, page: Page, thumbnail_path: str):
        if thumbnail_path:
            await page.click('text="选择封面"')
            await page.wait_for_selector("div.semi-modal-content:visible")
            await page.click('text="设置竖封面"')
            await page.wait_for_timeout(1000)  # 减少延迟：2秒 → 1秒
            # 定位到上传区域并点击
            await page.locator("div[class^='semi-upload upload'] >> input.semi-upload-hidden-input").set_input_files(thumbnail_path)
            await page.wait_for_timeout(1000)  # 减少延迟：2秒 → 1秒
            await page.locator("div[class^='extractFooter'] button:visible:has-text('完成')").click()
            # finish_confirm_element = page.locator("div[class^='confirmBtn'] >> div:has-text('完成')")
            # if await finish_confirm_element.count():
            #     await finish_confirm_element.click()
            # await page.locator("div[class^='footer'] button:has-text('完成')").click()

    async def set_location(self, page: Page, location: str = "青岛市"):
        print(f"开始设置位置: {location}")
        
        # 点击地点输入框
        print("等待地点输入框加载...")
        loc_ele = await page.wait_for_selector('div.d-text.d-select-placeholder.d-text-ellipsis.d-text-nowrap')
        print(f"已定位到地点输入框: {loc_ele}")
        await loc_ele.click()
        print("点击地点输入框完成")
        
        # 输入位置名称
        print(f"等待1秒后输入位置名称: {location}")
        await page.wait_for_timeout(1000)
        await page.keyboard.type(location)
        print(f"位置名称输入完成: {location}")

        # 等待下拉列表加载
        print("等待下拉列表加载...")
        dropdown_selector = 'div.d-popover.d-popover-default.d-dropdown.--size-min-width-large'
        await page.wait_for_timeout(1000)  # 减少延迟：3秒 → 1秒
        try:
            await page.wait_for_selector(dropdown_selector, timeout=3000)
            print("下拉列表已加载")
        except:
            print("下拉列表未按预期显示，可能结构已变化")

        # 增加等待时间以确保内容加载完成
        print("额外等待0.5秒确保内容渲染完成...")
        await page.wait_for_timeout(500)  # 减少延迟：1秒 → 0.5秒

        # 尝试更灵活的XPath选择器
        print("尝试使用更灵活的XPath选择器...")
        flexible_xpath = (
            f'//div[contains(@class, "d-popover") and contains(@class, "d-dropdown")]'
            f'//div[contains(@class, "d-options-wrapper")]'
            f'//div[contains(@class, "d-grid") and contains(@class, "d-options")]'
            f'//div[contains(@class, "name") and text()="{location}"]'
        )
        await page.wait_for_timeout(500)  # 减少延迟：3秒 → 0.5秒
        
        # 尝试定位元素
        print(f"尝试定位包含'{location}'的选项...")
        try:
            # 先尝试使用更灵活的选择器
            location_option = await page.wait_for_selector(
                flexible_xpath,
                timeout=3000
            )
            
            if location_option:
                print(f"使用灵活选择器定位成功: {location_option}")
            else:
                # 如果灵活选择器失败，再尝试原选择器
                print("灵活选择器未找到元素，尝试原始选择器...")
                location_option = await page.wait_for_selector(
                    f'//div[contains(@class, "d-popover") and contains(@class, "d-dropdown")]'
                    f'//div[contains(@class, "d-options-wrapper")]'
                    f'//div[contains(@class, "d-grid") and contains(@class, "d-options")]'
                    f'/div[1]//div[contains(@class, "name") and text()="{location}"]',
                    timeout=2000
                )
            
            # 滚动到元素并点击
            print("滚动到目标选项...")
            await location_option.scroll_into_view_if_needed()
            print("元素已滚动到视图内")
            
            # 增加元素可见性检查
            is_visible = await location_option.is_visible()
            print(f"目标选项是否可见: {is_visible}")
            
            # 点击元素
            print("准备点击目标选项...")
            await location_option.click()
            print(f"成功选择位置: {location}")
            return True
            
        except Exception as e:
            print(f"定位位置失败: {e}")
            
            # 打印更多调试信息
            print("尝试获取下拉列表中的所有选项...")
            try:
                all_options = await page.query_selector_all(
                    '//div[contains(@class, "d-popover") and contains(@class, "d-dropdown")]'
                    '//div[contains(@class, "d-options-wrapper")]'
                    '//div[contains(@class, "d-grid") and contains(@class, "d-options")]'
                    '/div'
                )
                print(f"找到 {len(all_options)} 个选项")
                
                # 打印前3个选项的文本内容
                for i, option in enumerate(all_options[:3]):
                    option_text = await option.inner_text()
                    print(f"选项 {i+1}: {option_text.strip()[:50]}...")
                    
            except Exception as e:
                print(f"获取选项列表失败: {e}")
                
            # 截图保存（取消注释使用）
            # await page.screenshot(path=f"location_error_{location}.png")
            return False

    async def main(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)


class XiaoHongShuImage(object):
    def __init__(
        self,
        title,
        image_paths,
        tags,
        publish_date: datetime,
        account_file,
        description: str = "",
        proxy=None,
        disable_proxy=True,
    ):
        self.title = title or ""
        self.image_paths = image_paths or []
        self.tags = tags or []
        self.publish_date = publish_date
        self.account_file = account_file
        self.description = description or ""
        self.date_format = '%Y年%m月%d日 %H:%M'
        self.local_executable_path = LOCAL_CHROME_PATH
        self.proxy = proxy
        self.disable_proxy = bool(disable_proxy)

    async def _click_first_topic_suggestion(self, page: Page, timeout_ms: int = 3000) -> bool:
        selectors = (
            ".suggestion",
            "[class*='suggestion']",
            "[data-decoration-id]",
            "[role='listbox'] [role='option']",
            "[role='option']",
        )
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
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

    async def _confirmed_topic_count(self, page: Page, tag: str) -> int:
        editors = page.locator("div.tiptap.ProseMirror[contenteditable='true'][role='textbox']")
        if await editors.count() > 0:
            topic_links = editors.first.locator("a.tiptap-topic")
        else:
            topic_links = page.locator("a.tiptap-topic")
        confirmed = 0
        for index in range(await topic_links.count()):
            item = topic_links.nth(index)
            try:
                topic_data = await item.get_attribute("data-topic") or ""
                topic_text = (await item.inner_text(timeout=500) or "").replace("[话题]#", "")
                if f'"name":"{tag}"' in topic_data.replace(" ", "") or topic_text.strip().lstrip("#") == tag:
                    confirmed += 1
            except Exception:
                continue
        return confirmed

    async def _confirm_topic(self, page: Page, editor, tag: str, previous_count: int) -> str:
        # 小红书当前 Tiptap 编辑器会在按 Enter 后把 #标签转换为 a.tiptap-topic。
        # 点击通用“第一条联想”可能只替换部分文本，留下类似“#818 18”的残片。
        await page.wait_for_timeout(350)
        await editor.press("Enter")
        await page.wait_for_timeout(500)
        confirmed_count = await self._confirmed_topic_count(page, tag)
        if confirmed_count > previous_count:
            return "enter"

        suggestions = editor.locator(".suggestion")
        if await suggestions.count() > 0:
            await suggestions.first.click(timeout=2000)
            await page.wait_for_timeout(500)
            confirmed_count = await self._confirmed_topic_count(page, tag)
            if confirmed_count > previous_count:
                return "suggestion"

        raise RuntimeError(f"小红书图文标签 #{tag} 未转换为正式话题")

    def _caption_text(self) -> str:
        parts = []
        clean_desc = (self.description or "").strip()
        if clean_desc:
            parts.append(clean_desc)
        clean_tags = []
        seen = set()
        for tag in self.tags:
            tag_text = str(tag).strip().lstrip("#")
            if not tag_text or tag_text in seen:
                continue
            seen.add(tag_text)
            if re.search(rf"(?<!\S)#{re.escape(tag_text)}(?=\s|$)", clean_desc, flags=re.IGNORECASE):
                continue
            clean_tags.append(f"#{tag_text}")
        if clean_tags:
            parts.append(" ".join(clean_tags))
        return "\n\n".join(parts).strip()

    async def _fill_title(self, page: Page) -> bool:
        title_text = (self.title or "").strip()[:20]
        if not title_text:
            return True

        selectors = [
            'input[placeholder*="填写标题"]',
            'input[placeholder*="请输入标题"]',
            'input[placeholder*="标题"]',
            '.title-container input',
            '.c-input_inner',
        ]
        for selector in selectors:
            try:
                locator = page.locator(selector).first
                if await locator.count() > 0 and await locator.is_visible():
                    await locator.click(timeout=3000)
                    await page.keyboard.press("Control+A")
                    await page.keyboard.press("Backspace")
                    await locator.fill(title_text)
                    await page.wait_for_timeout(500)
                    value = await locator.input_value(timeout=1000)
                    if title_text in value:
                        xiaohongshu_logger.info(f"  [+] 小红书图文标题已填写: {selector}")
                        return True
            except Exception as exc:
                xiaohongshu_logger.debug(f"  [-] 小红书图文标题选择器失败 {selector}: {exc}")

        await dump_xhs_debug(page, "xhs_image_title_fill_failed")
        return False

    async def _fill_caption_and_tags(self, page: Page) -> bool:
        caption = self._caption_text()
        if not caption:
            return True

        clean_desc = (self.description or "").strip()
        clean_tags = []
        seen = set()
        for tag in self.tags:
            tag_text = str(tag).strip().lstrip("#")
            if not tag_text or tag_text in seen:
                continue
            seen.add(tag_text)
            clean_desc = re.sub(
                rf"(?<!\S)#{re.escape(tag_text)}(?=\s|$)",
                " ",
                clean_desc,
                flags=re.IGNORECASE,
            )
            clean_tags.append(tag_text)
        clean_desc = re.sub(r"\s+", " ", clean_desc).strip()

        selectors = [
            "div.tiptap.ProseMirror[contenteditable='true'][role='textbox']",
            ".ql-editor",
            ".publish-editor .ql-editor",
            "div.ql-container .ql-editor",
            "div[contenteditable='true']",
            "[data-placeholder*='正文']",
            "[data-placeholder*='描述']",
            "[data-placeholder]",
        ]
        for selector in selectors:
            try:
                editor = page.locator(selector).first
                if await editor.count() == 0 or not await editor.is_visible():
                    continue

                await editor.click(timeout=3000)
                await page.wait_for_timeout(300)
                await page.keyboard.press("Control+A")
                await page.keyboard.press("Backspace")
                if clean_desc:
                    await page.keyboard.insert_text(clean_desc)
                for index, tag in enumerate(clean_tags, start=1):
                    if clean_desc or index > 1:
                        await page.keyboard.press("End")
                        await page.keyboard.press("Enter")
                    previous_count = await self._confirmed_topic_count(page, tag)
                    await editor.type("#" + tag)
                    confirm_method = await self._confirm_topic(page, editor, tag, previous_count)
                    xiaohongshu_logger.info(f"  [-] 小红书图文已确认标签 #{tag}: {confirm_method}")
                await page.wait_for_timeout(500)
                await editor.evaluate(
                    """el => {
                        el.dispatchEvent(new InputEvent('input', {
                            bubbles: true,
                            inputType: 'insertText',
                            data: el.innerText || el.textContent || ''
                        }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                        el.blur();
                    }"""
                )
                await page.wait_for_timeout(500)

                actual = ""
                try:
                    actual = await editor.inner_text(timeout=2000)
                except Exception:
                    actual = await editor.text_content(timeout=2000) or ""

                desc_ok = (not clean_desc) or clean_desc[:20] in actual
                tags_ok = True
                for tag in clean_tags:
                    if await self._confirmed_topic_count(page, tag) != 1:
                        tags_ok = False
                        break
                if tags_ok and clean_tags:
                    topic_residue = await editor.evaluate(
                        """(el) => Array.from(el.querySelectorAll('a.tiptap-topic')).map((topic) => {
                            let trailing = '';
                            let node = topic.nextSibling;
                            while (node) {
                                trailing += node.textContent || '';
                                node = node.nextSibling;
                            }
                            return trailing.replace(/[\u00a0\u200b]/g, '').trim();
                        })"""
                    )
                    tags_ok = all(not residue for residue in topic_residue)
                if desc_ok and tags_ok:
                    xiaohongshu_logger.info(f"  [+] 小红书图文正文/标签已填写: {selector}")
                    return True

                xiaohongshu_logger.warning(
                    f"  [!] 小红书图文正文写入未通过校验: selector={selector}, actual={actual[:80]!r}"
                )
            except Exception as exc:
                xiaohongshu_logger.debug(f"  [-] 小红书图文正文选择器失败 {selector}: {exc}")

        await dump_xhs_debug(page, "xhs_image_caption_fill_failed")
        return False

    async def _fill_metadata(self, page: Page) -> None:
        xiaohongshu_logger.info("  [-] 正在填写小红书图文标题、正文和标签...")
        if not await self._fill_title(page):
            raise RuntimeError("小红书图文标题填写失败，已停止发布")
        if not await self._fill_caption_and_tags(page):
            raise RuntimeError("小红书图文正文/标签填写失败，已停止发布")

    async def _click_publish(self, page: Page) -> None:
        if self.publish_date != 0:
            helper = XiaoHongShuVideo(
                title=self.title,
                file_path=self.image_paths[0],
                tags=self.tags,
                publish_date=self.publish_date,
                account_file=self.account_file,
                proxy=self.proxy,
            )
            await helper.set_schedule_time_xiaohongshu(page, self.publish_date)
            publish_button_selectors = [
                'button:has-text("定时发布")',
                'button.publish-btn:has-text("定时发布")',
                '.publish-footer button:has-text("定时发布")',
                'button[type="button"]:has-text("定时发布")',
            ]
        else:
            publish_button_selectors = [
                'button:has-text("发布")',
                'button.publish-btn:has-text("发布")',
                '.publish-footer button:has-text("发布")',
                'button[type="button"]:has-text("发布")',
                '.footer-btn button:has-text("发布")',
            ]

        selector, publish_btn = await wait_xhs_publish_button(page, publish_button_selectors)
        xiaohongshu_logger.info(f"  [+] 找到小红书图文发布按钮，选择器: {selector}")
        begin_publish_submission("点击小红书图文发布前")
        await publish_btn.click()
        xiaohongshu_logger.info("  [+] 已点击小红书图文发布按钮")
        await wait_xhs_publish_result(page)

    async def upload(self, playwright: Playwright) -> None:
        if not self.image_paths:
            raise ValueError("小红书图文发布缺少图片素材")

        launch_kwargs = {"headless": HEADLESS_FLAG}
        if self.local_executable_path:
            launch_kwargs["executable_path"] = self.local_executable_path

        proxy_config = _normalize_proxy(self.proxy)
        if self.disable_proxy and not self.proxy:
            launch_kwargs["env"] = {
                str(name): str(value)
                for name, value in os.environ.items()
                if str(name).lower() not in {"http_proxy", "https_proxy", "all_proxy"}
            }
            launch_kwargs.setdefault("args", []).extend(["--no-proxy-server", "--proxy-bypass-list=*"])
        if proxy_config:
            launch_kwargs["proxy"] = proxy_config
            xiaohongshu_logger.info(f"Using Proxy: {proxy_config.get('server')}")

        browser = await playwright.chromium.launch(**launch_kwargs)
        context = await browser.new_context(
            **build_context_options(
                viewport={"width": 1600, "height": 900},
                storage_state=f"{self.account_file}",
            )
        )

        page = await context.new_page()
        try:
            await open_xhs_image_publish_page(page)
            await dismiss_xhs_tour(page)
            xiaohongshu_logger.info(f"[+] 正在上传小红书图文，共 {len(self.image_paths)} 张")
            await set_xhs_image_files(page, self.image_paths)
            await wait_xhs_image_upload_ready(page)
            await self._fill_metadata(page)
            await self._click_publish(page)
            await save_storage_state_atomically(context, self.account_file)
            xiaohongshu_logger.success("  [-] 小红书图文发布成功，cookie 已更新")
        finally:
            await context.close()
            await browser.close()

    async def main(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)
