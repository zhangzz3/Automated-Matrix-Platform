# -*- coding: utf-8 -*-
from datetime import datetime

from utils.playwright_provider import Playwright, async_playwright, Page
import os
import asyncio
import socket

from config.conf import LOCAL_CHROME_PATH
from utils.base_social_media import set_init_script, HEADLESS_FLAG
from myUtils.browser_context import build_context_options
from myUtils.close_guide import try_close_guide
from utils.log import xiaohongshu_logger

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

XHS_UPLOAD_INPUT_SELECTORS = [
    "div[class^='upload-content'] input[class='upload-input']",
    "input.upload-input",
    "input[type='file']",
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
    """打开小红书发布页；新版入口连接被关闭时回退到旧上传入口。"""
    last_error = None
    try:
        xiaohongshu_logger.info("[-] 正在进入小红书创作服务平台首页...")
        await page.goto("https://creator.xiaohongshu.com/", wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(1500)
        await dismiss_xhs_tour(page)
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


async def dump_xhs_debug(page, prefix: str):
    """保存小红书发布页现场，方便定位平台页面变化。"""
    os.makedirs("logs", exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = os.path.join("logs", f"{prefix}_{timestamp}")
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
                locator = page.locator(selector).first
                if await locator.count() > 0 and await locator.is_visible() and not await locator.is_disabled():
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
        await context.storage_state(path=account_file)


class XiaoHongShuVideo(object):
    def __init__(self, title, file_path, tags, publish_date: datetime, account_file, thumbnail_path=None, proxy=None):
        self.title = title  # 视频标题
        self.file_path = file_path
        self.tags = tags
        self.publish_date = publish_date
        self.account_file = account_file
        self.date_format = '%Y年%m月%d日 %H:%M'
        self.local_executable_path = LOCAL_CHROME_PATH
        self.thumbnail_path = thumbnail_path
        self.proxy = proxy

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
        
        proxy_config = _normalize_proxy(self.proxy) or detect_xhs_proxy()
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

                    # 填写标签 - 小红书标签流程：
                    # 1. 输入 #标签 → 触发 API 获取推荐
                    # 2. 等待下拉列表出现 (.suggestion)
                    # 3. 按 Enter 选中 → 转换为 <a class="tiptap-topic">
                    for index, tag in enumerate(self.tags, start=1):
                        xiaohongshu_logger.info(f'  [-] 正在添加标签 {index}/{len(self.tags)}: #{tag}')

                        # 输入标签
                        await page.type(selector, "#" + tag)
                        await asyncio.sleep(0.3)

                        # 等待下拉列表出现（小红书会请求 API 获取推荐标签）
                        try:
                            # 等待建议列表出现
                            await page.wait_for_selector('.suggestion, [class*="suggestion"], [data-decoration-id]', timeout=2000, state='visible')
                            await asyncio.sleep(0.2)
                            xiaohongshu_logger.debug(f'  [+] 标签 #{tag} 的推荐列表已出现')
                        except Exception as e:
                            xiaohongshu_logger.warning(f'  [!] 标签 #{tag} 未找到推荐列表，直接确认: {str(e)[:50]}')

                        # 按 Enter 选择第一个推荐项（将 <span class="suggestion"> 转换为 <a class="tiptap-topic">）
                        await page.press(selector, "Enter")
                        await asyncio.sleep(0.3)

                        # 验证标签是否成功转换为链接
                        try:
                            topic_link = await page.locator('a.tiptap-topic').count()
                            if topic_link >= index:
                                xiaohongshu_logger.success(f'  [✓] 标签 #{tag} 已成功转换为话题链接')
                            else:
                                xiaohongshu_logger.warning(f'  [!] 标签 #{tag} 可能未正确转换')
                        except Exception:
                            pass

                    xiaohongshu_logger.info(f'  [+] 使用选择器 {selector} 成功添加{len(self.tags)}个话题')
                    content_filled = True
                    break
            except Exception as e:
                xiaohongshu_logger.debug(f'  [-] 内容选择器 {selector} 失败: {str(e)}')
                continue

        if not content_filled:
            xiaohongshu_logger.error('  [-] 所有内容选择器失败，标签未能添加')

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
        await publish_btn.click()
        publish_clicked = True
        xiaohongshu_logger.info('  [+] 已点击发布按钮')

        if not publish_clicked:
            xiaohongshu_logger.error('  [-] 所有发布按钮选择器失败，保存当前页面状态')
            await dump_xhs_debug(page, "xhs_publish_fail")
            raise RuntimeError("小红书发布按钮不可点击")

        await wait_xhs_publish_result(page)

        await context.storage_state(path=self.account_file)  # 保存cookie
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
