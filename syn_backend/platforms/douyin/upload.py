"""
抖音上传模块 - 提供视频上传和发布功能
"""
import os
import asyncio
import os
import time
import logging
import re
from pathlib import Path
from datetime import datetime
from utils.playwright_provider import async_playwright, Page
from typing import Dict, Any, Optional
# from config.conf import LOCAL_CHROME_PATH
from utils.base_social_media import HEADLESS_FLAG
from myUtils.browser_context import build_context_options, build_browser_args
from myUtils.close_guide import try_close_guide
from utils.video_probe import probe_video_metadata
from ..base import BasePlatform
from ..path_utils import resolve_cookie_file, resolve_video_file
from utils.runtime_paths import runtime_logs_dir
from myUtils.cancellation import TaskCancelled, begin_publish_submission, raise_if_cancelled

logger = logging.getLogger(__name__)

# Build tag for runtime identification (helps confirm which implementation is used).
DOUYIN_PLATFORM_UPLOAD_BUILD_TAG = "platforms/douyin/upload.py:js-evaluate-cover@2025-12-19"

# 引导弹窗选择器
DOUYIN_TOUR_CONTAINERS = [
    '[role="dialog"]',
    '.semi-modal',
    '.semi-dialog',
    '.guide-modal',
    '.semi-modal-content',
]

DOUYIN_TOUR_BTNS = [
    'button:has-text("下一步")',
    'button:has-text("知道了")',
    'button:has-text("跳过")',
    'button:has-text("关闭")',
]

# New UI XPaths (as of 2025-12) - best-effort (dynamic ids may change).
DOUYIN_COVER_CLICK_XPATH = "/html/body/div[@id='root']/div[@class='container-box']/div[@class='content-qNoE6N']/div[@class='micro-wrapper-OGvOEm']/div[@id='micro']/div[@id='garfish_app_for_douyin_creator_content_6fue1nrv']/div/div[2]/div[@id='root']/div[@class='card-container-creator-layout micro-LlzqtC new-layout']/div[@id='DCPF']/div[@class='container-pSH0u4']/div[@class='content-left-F3wKrk']/div[@class='form-container-MDtobK new-laytout']/div[@class='container-EMGgQp'][1]/div[2]/div[@class='content-obt4oA new-layout-sLYOT6'][1]/div[@class='content-child-V0CB7w content-limit-width-zybqBW']/div/div[@class='content-upload-new']/div[@class='wrapper-NN3Jh1']/div[@class='coverControl-CjlzqC'][1]/div[@class='cover-Jg3T4p']/div[@class='filter-k_CjvJ']"
DOUYIN_TITLE_INPUT_XPATH = "/html/body/div[@id='root']/div[@class='container-box']/div[@class='content-qNoE6N']/div[@class='micro-wrapper-OGvOEm']/div[@id='micro']/div[@id='garfish_app_for_douyin_creator_content_6fue1nrv']/div/div[2]/div[@id='root']/div[@class='card-container-creator-layout micro-LlzqtC new-layout']/div[@id='DCPF']/div[@class='container-pSH0u4']/div[@class='content-left-F3wKrk']/div[@class='form-container-MDtobK new-laytout']/div[@class='container-EMGgQp'][1]/div[2]/div[@class='publish-mention-wrapper-LWv5ed']/div[@class='content-obt4oA new-layout-sLYOT6']/div[@class='content-child-V0CB7w content-limit-width-zybqBW']/div/div[@class='editor-container-zRPSAi']/div[@class='editor-comp-publish-container-d4oeQI']/div[@class='editor-kit-root-container']/div[1]/div[@class='container-sGoJ9f']/div[@class='semi-input-wrapper semiInput-EyEyPL semi-input-wrapper__with-suffix semi-input-wrapper-default']/input[@class='semi-input semi-input-default']"
DOUYIN_COVER_VERTICAL_STEP_XPATH = "/html/body/div[@class='dy-creator-content-portal']/div[@class='modal-ExKlcK']/div[@class='dy-creator-content-modal-wrap']/div[@id='dialog-1']/div[@class='dy-creator-content-modal-content  undefined dy-creator-content-modal-content-height-set']/div[@id='dy-creator-content-modal-body']/div[@class='container-IaxQlJ']/div[@class='container-dTKE_6']/div[@class='steps-cgzd9T']/div[@class='step-dXVbPX step-active-AWDV7U']"
DOUYIN_COVER_DONE_BTN_XPATH = "/html/body/div[@class='dy-creator-content-portal']/div[@class='modal-ExKlcK']/div[@class='dy-creator-content-modal-wrap']/div[@id='dialog-1']/div[@class='dy-creator-content-modal-content  undefined dy-creator-content-modal-content-height-set']/div[@id='dy-creator-content-modal-body']/div[@class='container-IaxQlJ']/div[@class='wrap-qrLdpF']/div[@class='main-DAkOod']/div[@class='buttons-BoCvr4']/button[@class='semi-button semi-button-primary semi-button-light primary-RstHX_']"

# New cover UI selectors (2025-12): "编辑封面" trigger and different "完成" button classes by orientation.
DOUYIN_COVER_EDIT_TITLE_CSS = ".title-wA45Xd:has-text('编辑封面')"
DOUYIN_COVER_DONE_PRIMARY_CSS = "button.semi-button.semi-button-primary.semi-button-light.primary-RstHX_:has-text('完成')"
DOUYIN_COVER_DONE_SECONDARY_CSS = "button.semi-button.semi-button-primary.semi-button-light.secondary-zU1YLr:has-text('完成')"

DOUYIN_TITLE_INPUT_FALLBACK_XPATHS = [
    "//div[contains(@class,'editor-kit-root-container')]//div[contains(@class,'container-sGoJ9f')]//input[contains(@class,'semi-input')]",
    "//div[contains(@class,'editor-kit-root-container')]//input[contains(@class,'semi-input')]",
]

DOUYIN_TITLE_INPUT_FALLBACK_CSS = [
    'input[placeholder*="填写作品标题"]',
    "div.editor-kit-root-container div.container-sGoJ9f input.semi-input",
    "div.editor-kit-root-container input.semi-input",
]

DOUYIN_VIDEO_DESCRIPTION_SELECTORS = [
    'textarea[placeholder*="添加作品简介"]',
    'textarea[placeholder*="作品简介"]',
    'textarea[placeholder*="简介"]',
    'textarea[maxlength="1000"]',
    "xpath=//*[normalize-space(text())='作品描述']/following::textarea[1]",
    '[contenteditable="true"][data-placeholder*="作品简介"]',
    '[contenteditable="true"][placeholder*="作品简介"]',
    ".zone-container",
]

DOUYIN_COVER_REQUIRED_TOAST_TEXT = "请设置封面后再发布"


async def dismiss_douyin_tour(page: Page, max_attempts: int = 6):
    """关闭抖音引导弹窗（优化版：快速检测，早期退出）"""
    for attempt in range(max_attempts):
        has_popup = False
        # 快速检测：只检查第一个可见的弹窗
        for sel in DOUYIN_TOUR_CONTAINERS:
            try:
                loc = page.locator(sel).first
                if await loc.is_visible(timeout=500):
                    has_popup = True
                    break
            except:
                continue

        if not has_popup:
            return  # 没有弹窗，立即退出

        # 尝试点击关闭按钮
        clicked = False
        for btn_sel in DOUYIN_TOUR_BTNS:
            try:
                btn = page.locator(btn_sel).first
                if await btn.is_visible(timeout=500):
                    await btn.click(timeout=1000)
                    clicked = True
                    await page.wait_for_timeout(200)  # 减少等待时间
                    break
            except:
                continue

        if not clicked:
            # 如果所有按钮都点不到，说明弹窗可能已经消失或无法关闭，退出
            return


class DouyinUpload(BasePlatform):
    """抖音上传处理类"""
    
    def __init__(self):
        super().__init__(platform_code=3, platform_name="抖音")
        self.upload_url = "https://creator.douyin.com/creator-micro/content/upload"

    async def _save_page_snapshot(self, page: Page, prefix: str) -> Dict[str, Any]:
        """保存当前页面截图与 HTML，返回可写入任务结果的证据。"""
        evidence: Dict[str, Any] = {
            "url": getattr(page, "url", ""),
            "screenshot": None,
            "html": None,
        }
        try:
            log_dir = runtime_logs_dir()
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            png = log_dir / f"{prefix}_{ts}.png"
            html_path = log_dir / f"{prefix}_{ts}.html"
            ocr_path = log_dir / f"{prefix}_{ts}.ocr.txt"

            try:
                await page.screenshot(path=str(png), full_page=True)
                evidence["screenshot"] = str(png)
            except Exception:
                pass

            try:
                html = await page.content()
                html_path.write_text(html, encoding="utf-8")
                evidence["html"] = str(html_path)
            except Exception:
                pass

            # Optional OCR on screenshot (helps when selectors are unstable but UI text is visible)
            try:
                import os
                from automation.ocr_client import ocr_image_bytes  # lazy import

                if os.getenv("SILICONFLOW_API_KEY") and png.exists():
                    text = ocr_image_bytes(
                        png.read_bytes(),
                        prompt="识别图中与发布/上传/弹窗相关的关键文字，按行输出。",
                    )
                    if text:
                        ocr_path.write_text(text, encoding="utf-8")
            except Exception:
                pass

            logger.info(f"[DouyinUpload] 已保存调试文件: {png.name}, {html_path.name}")
        except Exception as e:
            logger.warning(f"[DouyinUpload] 保存调试文件失败（忽略）: {e}")
        return evidence

    async def _debug_dump(self, page: Page, prefix: str) -> None:
        """保存截图与 HTML，便于排查页面改版导致的定位失败。"""
        await self._save_page_snapshot(page, prefix)
    
    async def login(self, *args, **kwargs):
        """登录功能在 login.py 中实现"""
        raise NotImplementedError("请使用 DouyinLogin 类进行登录")

    async def _click_image_tab(self, page: Page) -> bool:
        """切换到「发布图文」Tab — 轮询等待 DOM 渲染后 JS 直接点击"""
        logger.info("[DouyinUpload] 等待页面加载并查找「发布图文」Tab...")

        # 轮询等待直到 DOM 中出现「发布图文」文字（最多 15 秒）
        for attempt in range(6):
            # 用 JS 在 DOM 中搜索
            found = await page.evaluate("""() => {
                const divs = document.querySelectorAll('div');
                for (const d of divs) {
                    const t = (d.textContent || '').trim();
                    if (t === '发布图文') return d.className || 'exact_match';
                }
                for (const d of divs) {
                    const t = (d.textContent || '').trim();
                    if (t.startsWith('发布图文') && t.length < 16) return d.className || 'prefix_match';
                }
                return null;
            }""")
            if found:
                logger.info(f"[DouyinUpload] 检测到 Tab ({found})，尝试 {attempt + 1}")
                break
            logger.info(f"[DouyinUpload] 第 {attempt + 1}/6 次扫描，「发布图文」未出现，等待...")
            await page.wait_for_timeout(2500)
        else:
            # 6 次都没找到，dump 页面信息
            try:
                tabs_dump = await page.evaluate("""() => {
                    const divs = document.querySelectorAll('div');
                    const items = [];
                    divs.forEach(d => {
                        const t = (d.textContent || '').trim();
                        if (t.includes('发布') || t.includes('tab')) items.push(t.substring(0, 50));
                    });
                    return items.slice(0, 30);
                }""")
                logger.warning(f"[DouyinUpload] 页面上包含「发布」/「tab」的元素: {tabs_dump}")
            except Exception:
                pass
            logger.warning("[DouyinUpload] 15 秒内未找到「发布图文」Tab，页面可能未完全加载")
            return

        # 点击 Tab（去掉 visibility 检查，直接用 JS click）
        clicked = await page.evaluate("""() => {
            const divs = document.querySelectorAll('div');
            for (const d of divs) {
                const t = (d.textContent || '').trim();
                if (t === '发布图文') { d.click(); return 'exact'; }
            }
            for (const d of divs) {
                const t = (d.textContent || '').trim();
                if (t.startsWith('发布图文') && t.length < 16) { d.click(); return 'prefix'; }
            }
            return null;
        }""")

        if not clicked:
            logger.warning("[DouyinUpload] JS 点击失败，尝试 Playwright click")
            try:
                await page.get_by_text("发布图文").first.click(timeout=5000)
            except Exception as e:
                logger.warning(f"[DouyinUpload] Playwright click 也失败: {e}")
                return

        # 等待图片 input 出现（最多重试 3 次）
        for i in range(3):
            try:
                await page.wait_for_selector('input[accept*="image"]', timeout=5000)
                logger.info("[DouyinUpload] 已切换到图文 Tab")
                return True
            except Exception:
                logger.info(f"[DouyinUpload] 等待图片 input... ({i + 1}/3)")
                await page.wait_for_timeout(2000)

        logger.warning("[DouyinUpload] 点击 Tab 后图片 input 未出现，可能页面仍在加载")
        return False
    
    async def upload(self,
                    account_file: str,
                    title: str,
                    file_path: str,
                    tags: list,
                    publish_date: Optional[Any] = None,
                    thumbnail_path: Optional[str] = None,
                    product_link: str = '',
                    product_title: str = '',
                    proxy: Optional[Dict[str, str]] = None,
                    enable_third_party: bool = True,
                    location: str = '',
                    **kwargs) -> Dict[str, Any]:
        """
        上传并发布抖音视频

        Args:
            account_file: Cookie文件路径
            title: 视频标题
            file_path: 视频文件路径
            tags: 标签列表
            publish_date: 定时发布时间（None表示立即发布）
            thumbnail_path: 封面图路径
            product_link: 商品链接
            product_title: 商品标题
            proxy: 代理配置，格式如 {"server": "http://proxy.example.com:8080"}
            enable_third_party: 是否启用第三方平台同步（头条/西瓜），默认True
            location: 地理位置（POI），如 "北京市朝阳区"

        Returns:
            上传结果
        """
        try:
            async with async_playwright() as playwright:
                logger.info(f"[DouyinUpload] 实现版本: {DOUYIN_PLATFORM_UPLOAD_BUILD_TAG} (file={__file__})")

                content_type = kwargs.get("content_type", "video")
                description = str(kwargs.get("description") or "")

                # 🆕 标题清理逻辑（从旧版迁移）
                clean_title = str(title).splitlines()[0].strip()
                if "#" in clean_title:
                    clean_title = clean_title.split("#", 1)[0].strip()
                    logger.info(f"[DouyinUpload] 标题已清理: {title} -> {clean_title}")
                title = clean_title

                account_file = resolve_cookie_file(account_file)
                if content_type == "image":
                    image_paths = kwargs.get("image_paths") or [file_path]
                    if not image_paths:
                        raise ValueError("抖音图文发布缺少图片素材")
                    if len(image_paths) > 30:
                        raise ValueError(f"抖音图文最多支持 30 张图片，当前为 {len(image_paths)} 张")
                    resolved_image_paths = [resolve_video_file(path) for path in image_paths if path]
                    missing = [path for path in resolved_image_paths if not Path(str(path)).is_file()]
                    if missing:
                        raise FileNotFoundError(f"抖音图文图片文件不存在: {missing}")
                    invalid = [
                        path for path in resolved_image_paths
                        if Path(str(path)).suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}
                    ]
                    if invalid:
                        raise ValueError(f"抖音图文仅支持 JPG、JPEG、PNG、WEBP 图片: {invalid}")
                    file_path = resolved_image_paths[0]
                    kwargs["image_paths"] = resolved_image_paths
                else:
                    file_path = resolve_video_file(file_path)
                account_id_for_verification = str(kwargs.get("account_id") or Path(str(account_file)).stem)
                account_name_for_verification = str(kwargs.get("account_name") or account_id_for_verification)

                if content_type == "image":
                    cover_aspect_ratio = None
                else:
                    video_meta = probe_video_metadata(file_path)
                    cover_aspect_ratio = video_meta.get("cover_aspect_ratio")
                    logger.info(
                        f"[DouyinUpload] 视频元数据: {video_meta.get('width')}x{video_meta.get('height')} "
                        f"({video_meta.get('aspect_ratio')}, {video_meta.get('orientation')}), cover={cover_aspect_ratio}"
                    )
                
                publish_dt: Optional[datetime] = None
                if publish_date:
                    if isinstance(publish_date, datetime):
                        publish_dt = publish_date
                    elif isinstance(publish_date, (int, float)):
                        publish_dt = datetime.fromtimestamp(publish_date)
                    elif isinstance(publish_date, str):
                        s = publish_date.strip().replace("T", " ").replace("Z", "")
                        try:
                            publish_dt = datetime.fromisoformat(s)
                        except Exception:
                            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                                try:
                                    publish_dt = datetime.strptime(s, fmt)
                                    break
                                except Exception:
                                    continue

                    # 抖音定时发布规则验证：2小时后~14天内
                    if publish_dt:
                        now = datetime.now()
                        time_diff = (publish_dt - now).total_seconds()
                        min_delay = 2 * 3600  # 2小时
                        max_delay = 14 * 24 * 3600  # 14天

                        if time_diff < min_delay:
                            raise ValueError(
                                f"抖音定时发布时间必须在2小时后，当前距离: {int(time_diff / 60)}分钟"
                            )
                        if time_diff > max_delay:
                            raise ValueError(
                                f"抖音定时发布时间不能超过14天，当前距离: {int(time_diff / 86400)}天"
                            )
                # Use Chromium for Douyin publish.
                browser_options = build_browser_args()
                browser_options["headless"] = HEADLESS_FLAG
                logger.info(
                    f"[DouyinUpload] 浏览器模式: content_type={content_type}, "
                    f"headless={browser_options['headless']}"
                )
                # Do not pass empty executable_path, otherwise Playwright may try to spawn '.' (ENOENT)
                if not browser_options.get("executable_path"):
                    browser_options.pop("executable_path", None)
                    logger.info("[DouyinUpload] 使用 Playwright 内置 Chromium")
                else:
                    logger.info(f"[DouyinUpload] 使用本地 Chromium: {browser_options['executable_path']}")

                # 🆕 代理支持（从旧版迁移）
                if proxy:
                    browser_options['proxy'] = proxy
                    logger.info(f"[DouyinUpload] 使用代理: {proxy.get('server', 'unknown')}")
                else:
                    browser_options["env"] = {
                        str(name): str(value)
                        for name, value in os.environ.items()
                        if str(name).lower() not in {"http_proxy", "https_proxy", "all_proxy"}
                    }
                    browser_options.setdefault("args", []).extend(["--no-proxy-server", "--proxy-bypass-list=*"])

                browser = await playwright.chromium.launch(**browser_options)
                context = await browser.new_context(**build_context_options(storage_state=account_file))
                # Douyin creator closes the connection when the shared stealth script is injected
                # with an authenticated creator session. Keep the normal browser context here.
                page = await context.new_page()

                # ✅ 添加 dialog 事件监听器，自动关闭浏览器确认对话框（避免按钮失效）
                async def handle_dialog(dialog):
                    logger.warning(f"[DouyinUpload] 检测到浏览器弹窗: type={dialog.type}, message={dialog.message}")
                    try:
                        # 自动接受所有对话框（alert/confirm/prompt）
                        await dialog.accept()
                        logger.info(f"[DouyinUpload] 已自动关闭弹窗: {dialog.type}")
                    except Exception as e:
                        logger.error(f"[DouyinUpload] 关闭弹窗失败: {e}")

                page.on("dialog", handle_dialog)

                # 访问上传页面。抖音创作者中心偶发 DNS/连接重置，直接失败会让立即发布误报。
                await self._goto_upload_page(page)

                # 处理可能的验证码
                await self._check_and_handle_verification(
                    page,
                    account_id_for_verification,
                    account_name=account_name_for_verification,
                    task_title=title,
                )

                # 快速关闭引导（减少尝试次数）
                await dismiss_douyin_tour(page, max_attempts=3)

                # 图文发布：先切换到图文 Tab
                if content_type == "image":
                    if not await self._click_image_tab(page):
                        raise RuntimeError("抖音图文入口未加载完成，未找到图片上传控件")

                logger.info(f"[DouyinUpload] 正在上传: {title}")

                # 上传文件
                if content_type == "image":
                    paths = kwargs.get("image_paths")
                    upload_paths = paths if (paths and isinstance(paths, list) and len(paths) > 0) else [file_path]
                    logger.info(f"[DouyinUpload] 上传 {len(upload_paths)} 张图片")
                    img_input = page.locator('input[accept*="image"]').first
                    try:
                        await img_input.set_input_files(upload_paths, timeout=30000)
                    except Exception as e:
                        logger.error(f"[DouyinUpload] 图片上传 input 设置失败: {e}")
                        raise
                else:
                    await page.locator("div[class^='container'] input").set_input_files(file_path)

                # 等待进入发布页面
                await self._wait_for_upload_page(page)
                await dismiss_douyin_tour(page, max_attempts=2)

                if content_type == "image":
                    # 图文页的文案编辑器通常在图片上传完成后才稳定渲染。
                    # 先等上传完成，文案最后在封面确认后填写，避免被页面刷新/弹窗覆盖。
                    await self._wait_for_video_upload(page)
                else:
                    # 视频模式保留原顺序：上传过程中即可填写标题/话题。
                    await self._fill_title_and_tags(
                        page,
                        title,
                        tags,
                        enable_third_party=enable_third_party,
                        content_type=content_type,
                        description=description,
                    )

                # 视频保持原有选曲顺序；图文封面编辑可能把已选音乐时长重置为
                # 00:00，因此图文必须等全部表单编辑结束后再挂载音乐。
                selected_music = kwargs.get("music")
                music_evidence = None
                if (content_type != "image" and isinstance(selected_music, dict)
                        and selected_music.get("music_id")):
                    music_evidence = await self._set_music(page, selected_music)
                if content_type != "image":
                    await self._wait_for_video_upload(page)
                
                # 设置封面（尽量设置，避免"请设置封面后再发布"）
                await self._set_thumbnail_best_effort(
                    page,
                    thumbnail_path,
                    cover_aspect_ratio=cover_aspect_ratio,
                    content_type=content_type,
                )

                if content_type == "image":
                    # 图文文案放在发布前最后写入，防止封面弹窗或上传完成状态重绘清空文案。
                    await self._wait_cover_modal_closed(page, timeout_ms=12000)
                    await self._fill_title_and_tags(
                        page,
                        title,
                        tags,
                        enable_third_party=enable_third_party,
                        content_type=content_type,
                        description=description,
                    )

                # 设置地理位置（如果提供）
                if location:
                    await self._set_location(page, location)

                # 设置商品链接（如果提供）
                if product_link and product_title:
                    await self._set_product_link(page, product_link, product_title)
                
                # 设置定时发布（如果提供）
                if publish_dt:
                    await self._set_schedule_time(page, publish_dt)

                if (content_type == "image" and isinstance(selected_music, dict)
                        and selected_music.get("music_id")):
                    await self._wait_cover_modal_closed(page, timeout_ms=12000)
                    await self._wait_for_video_upload(page)
                    music_evidence = await self._set_music(page, selected_music)

                if music_evidence:
                    from platforms.douyin.music import verify_music_on_form

                    await verify_music_on_form(page, music_evidence)

                # 点击发布
                publish_evidence = await self._publish_video(
                    page,
                    thumbnail_path,
                    account_id=account_id_for_verification,
                    account_name=account_name_for_verification,
                    task_title=title,
                    cover_aspect_ratio=cover_aspect_ratio,
                    task_id=kwargs.get("task_id"),
                )

                # 保存Cookie
                await context.storage_state(path=account_file)
                logger.info("[DouyinUpload] Cookie已更新")
                
                await browser.close()
                
                return {
                    "success": True,
                    "message": "视频发布成功",
                    "video_url": publish_evidence.get("url"),
                    "evidence": publish_evidence,
                    "data": {
                        "title": title,
                        "file_path": file_path,
                        "music": music_evidence,
                        "evidence": publish_evidence,
                    }
                }
                
        except TaskCancelled:
            raise
        except Exception as e:
            logger.exception(f"[DouyinUpload] 上传失败: {e}")
            try:
                if 'page' in locals():
                    await self._debug_dump(page, "douyin_upload_exception")
            except Exception:
                pass
            # ⚠️ 确保异常时也关闭浏览器，避免资源泄露
            try:
                if 'browser' in locals():
                    await browser.close()
            except Exception:
                pass
            return {
                "success": False,
                "message": str(e) or repr(e)
            }

    async def _goto_upload_page(self, page: Page) -> None:
        """Open the upload page with retries for transient Chromium network failures."""
        transient_markers = (
            "ERR_NAME_NOT_RESOLVED",
            "ERR_CONNECTION_CLOSED",
            "ERR_CONNECTION_RESET",
            "ERR_TIMED_OUT",
            "ERR_NETWORK_CHANGED",
        )
        last_error: Optional[Exception] = None

        for attempt in range(1, 5):
            try:
                logger.info(f"[DouyinUpload] 打开上传页，尝试 {attempt}/4: {self.upload_url}")
                response = await page.goto(
                    self.upload_url,
                    wait_until="domcontentloaded",
                    timeout=60000,
                )
                status = response.status if response else None
                logger.info(f"[DouyinUpload] 上传页已打开: status={status}, url={page.url}")
                return
            except Exception as e:
                last_error = e
                message = str(e)
                is_transient = any(marker in message for marker in transient_markers)
                logger.warning(f"[DouyinUpload] 打开上传页失败 {attempt}/4: {message}")
                if attempt >= 4 or not is_transient:
                    break
                await page.wait_for_timeout(2000 * attempt)

        raise last_error if last_error else TimeoutError("[DouyinUpload] 打开上传页失败")

    async def _fill_title_best_effort(self, page: Page, title: str) -> bool:
        desired = (title or "").strip()[:30]
        if not desired:
            return False

        candidates = [
            f"xpath={DOUYIN_TITLE_INPUT_XPATH}",
            *[f"xpath={xp}" for xp in DOUYIN_TITLE_INPUT_FALLBACK_XPATHS],
            *DOUYIN_TITLE_INPUT_FALLBACK_CSS,
            "text=作品标题 >> xpath=../following-sibling::div[1]//input",
        ]

        for selector in candidates:
            try:
                loc = page.locator(selector).first
                if await loc.count() == 0 or not await loc.is_visible():
                    continue
                await loc.click()
                await loc.fill(desired)
                await page.wait_for_timeout(100)
                try:
                    val = await loc.input_value()
                    if (val or "") == desired or desired in (val or ""):
                        return True
                except Exception:
                    return True
            except Exception:
                continue

        # contenteditable fallback - 使用 JavaScript 直接设置，避免慢速逐字符输入
        try:
            titlecontainer = page.locator(".notranslate").first
            if await titlecontainer.count() and await titlecontainer.is_visible():
                await titlecontainer.click()
                # 使用 JavaScript 直接设置 textContent/innerText（快速）
                await titlecontainer.evaluate(f"el => {{ el.textContent = '{desired}'; el.innerText = '{desired}'; }}")
                # 触发 input 事件让前端感知变化
                await titlecontainer.evaluate("el => el.dispatchEvent(new Event('input', { bubbles: true }))")
                await page.wait_for_timeout(100)
                return True
        except Exception:
            pass
        return False

    async def _find_video_description_editor(self, page: Page):
        """Locate the video introduction editor used below the title field."""
        for selector in DOUYIN_VIDEO_DESCRIPTION_SELECTORS:
            try:
                editor = page.locator(selector).first
                if await editor.count() > 0 and await editor.is_visible(timeout=1000):
                    logger.info(f"[DouyinUpload] 找到视频简介框: {selector}")
                    return editor, selector
            except Exception:
                continue
        return None, None

    async def _pick_any_cover_in_modal(self, page: Page) -> bool:
        selectors = [
            "div.dy-creator-content-portal img",
            "div.dy-creator-content-modal img",
            "[role='dialog'] img",
            "img",
        ]
        for sel in selectors:
            try:
                img = page.locator(sel).first
                if await img.count() and await img.is_visible():
                    await img.click()
                    await page.wait_for_timeout(200)
                    return True
            except Exception:
                continue
        return False

    def _cover_modal_locator(self, page: Page):
        # Douyin cover selector lives under these portal/modal containers.
        return page.locator("div.dy-creator-content-modal, div.dy-creator-content-portal")

    async def _is_cover_modal_open(self, page: Page) -> bool:
        try:
            loc = self._cover_modal_locator(page).first
            if (await loc.count()) > 0 and await loc.is_visible():
                return True
        except Exception:
            pass
        # 图文发布封面弹窗：class="card-gkf5WW full-q_Xr0F" + title="设置封面"
        try:
            image_modal = page.locator('div.card-gkf5WW.full-q_Xr0F').first
            if (await image_modal.count()) > 0 and await image_modal.is_visible():
                title_text = await image_modal.locator('div.title-UUrMOP').first.inner_text()
                if title_text and '设置封面' in title_text:
                    return True
        except Exception:
            pass
        return False

    async def _wait_cover_modal_closed(self, page: Page, timeout_ms: int = 20000) -> None:
        """
        Avoid clicking publish while the cover modal is still open (user may be choosing a cover).
        Best-effort: if a visible "完成/确定" button exists and is enabled, click once.
        """
        start = time.monotonic()
        while time.monotonic() - start < timeout_ms / 1000:
            if not await self._is_cover_modal_open(page):
                return

            try:
                # 图文封面弹窗优先使用确定按钮（避免点到其他确定按钮）
                img_confirm = page.locator(
                    "div.card-gkf5WW.full-q_Xr0F button.submit-eXWVUP"
                ).first
                if await img_confirm.count() and await img_confirm.is_visible() and await img_confirm.is_enabled():
                    await img_confirm.click(timeout=2000)
                    logger.info("[DouyinUpload] 已点击图文封面确定按钮，等待关闭")
                    await page.wait_for_timeout(500)
                    continue

                for sel in [
                    "div#tooltip-container button:visible:has-text('完成')",
                    "button:visible:has-text('完成')",
                    "button:visible:has-text('确定')",
                    "button:visible:has-text('确认')",
                ]:
                    btn = page.locator(sel).first
                    if await btn.count() and await btn.is_visible() and await btn.is_enabled():
                        await btn.click(timeout=2000)
                        await page.wait_for_timeout(500)
                        break
            except Exception:
                pass

            await asyncio.sleep(0.3)

        raise TimeoutError("封面弹窗长时间未关闭（可能被引导/弹窗遮挡或网络过慢）")

    async def _dismiss_blocking_overlays(self, page: Page, rounds: int = 4) -> None:
        """Dismiss Douyin guides/upsells that can block the publish button."""
        for _ in range(rounds):
            clicked = False

            # 优先关闭图文封面弹窗（会完全阻挡发布按钮）
            try:
                img_confirm = page.locator(
                    "div.card-gkf5WW.full-q_Xr0F button.submit-eXWVUP"
                ).first
                if await img_confirm.count() and await img_confirm.is_visible(timeout=500):
                    await img_confirm.click(timeout=2000)
                    logger.info("[DouyinUpload] 已关闭图文封面弹窗（确定）")
                    clicked = True
                    await page.wait_for_timeout(500)
                    continue
            except Exception:
                pass

            # Text-first handling for guide bubbles and the horizontal-cover upsell.
            for text in ("我知道了", "暂不设置", "知道了", "跳过"):
                try:
                    loc = page.get_by_text(text, exact=True).first
                    if await loc.count() and await loc.is_visible(timeout=500):
                        await loc.click(timeout=1500)
                        logger.info(f"[DouyinUpload] 已关闭阻挡弹窗/引导: {text}")
                        clicked = True
                        await page.wait_for_timeout(500)
                        break
                except Exception:
                    continue

            if clicked:
                continue

            # Douyin's posting assistant bubble can sit above the cover modal and
            # block the real publish/cover controls. Close only that specific bubble.
            try:
                assistant_closed = await page.evaluate("""
                () => {
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== 'none' &&
                               style.visibility !== 'hidden' &&
                               rect.width > 0 &&
                               rect.height > 0;
                    };
                    const roots = Array.from(document.querySelectorAll('div, section, aside'))
                        .filter(el => visible(el) && (el.innerText || '').includes('我是发文助手'));
                    for (const root of roots) {
                        const buttons = Array.from(root.querySelectorAll('button, [role="button"], div, span'))
                            .filter(el => visible(el) && (el.innerText || '').trim() === '完成');
                        const target = buttons[0];
                        if (target) {
                            target.click();
                            return true;
                        }
                    }
                    return false;
                }
                """)
                if assistant_closed:
                    logger.info("[DouyinUpload] 已关闭发文助手弹窗")
                    clicked = True
                    await page.wait_for_timeout(500)
                    continue
            except Exception:
                pass

            # Fallback: click visible close icons in modal/portal containers.
            try:
                closed = await page.evaluate("""
                () => {
                    const roots = Array.from(document.querySelectorAll(
                        '.dy-creator-content-portal, .dy-creator-content-modal-wrap, .semi-modal, [role="dialog"]'
                    )).filter(el => {
                        const style = window.getComputedStyle(el);
                        return style.display !== 'none' && style.visibility !== 'hidden';
                    });
                    const candidates = roots.flatMap(root => Array.from(root.querySelectorAll('button, [role="button"], svg, span, div')))
                        .filter(el => {
                            const text = (el.innerText || el.getAttribute('aria-label') || '').trim();
                            const cls = el.className && typeof el.className === 'string' ? el.className : '';
                            const rect = el.getBoundingClientRect();
                            if (rect.width <= 0 || rect.height <= 0) return false;
                            return text === '×' || text === '关闭' || text.toLowerCase() === 'close' ||
                                   cls.includes('close') || cls.includes('Close');
                        });
                    const target = candidates.find(el => {
                        const rect = el.getBoundingClientRect();
                        return rect.top >= 0 && rect.top < window.innerHeight && rect.left >= 0 && rect.left < window.innerWidth;
                    });
                    if (!target) return false;
                    target.click();
                    return true;
                }
                """)
                if closed:
                    logger.info("[DouyinUpload] 已点击阻挡弹窗关闭按钮")
                    await page.wait_for_timeout(500)
                    continue
            except Exception:
                pass

            break

    async def _set_thumbnail_best_effort(
        self,
        page: Page,
        thumbnail_path: Optional[str],
        *,
        cover_aspect_ratio: Optional[str] = None,
        content_type: str = "video",
    ) -> None:
        """
        设置封面（使用旧版 uploader 的稳定逻辑）
        """
        try:
            logger.info(f"[DouyinUpload] 开始设置封面（视频比例={cover_aspect_ratio}, content_type={content_type}）")

            is_image = content_type == "image"

            # 步骤1: 点击编辑封面入口（多个 fallback）
            clicked = False
            for sel in [
                ".title-wA45Xd:has-text('编辑封面')",
                'text="编辑封面"',
                'text="选择封面"',
                'text="设置封面"',
                'text=/选择封面|设置封面/',
            ]:
                try:
                    await page.click(sel, timeout=2000)
                    clicked = True
                    logger.info(f"[DouyinUpload] ✅ 已点击封面入口: {sel}")
                    break
                except Exception:
                    continue

            if not clicked:
                logger.warning("[DouyinUpload] 未找到封面入口按钮")
                return

            # 步骤2: 等待封面弹窗出现（等待真正的 modal，不是 portal 容器）
            try:
                await page.wait_for_selector(
                    "div.dy-creator-content-modal:visible, div.dy-creator-content-modal-wrap:visible",
                    timeout=8000
                )
                logger.info("[DouyinUpload] ✅ 封面弹窗已出现")
            except Exception as e:
                # Fallback: 检查是否有 role=dialog 或图文封面弹窗
                try:
                    await page.wait_for_selector('[role="dialog"]:visible', timeout=3000)
                    logger.info("[DouyinUpload] ✅ 封面弹窗已出现（dialog）")
                except Exception:
                    # 图文封面弹窗使用不同 DOM，直接检查确定按钮
                    if is_image:
                        try:
                            await page.wait_for_selector(
                                "div.card-gkf5WW.full-q_Xr0F button.submit-eXWVUP",
                                timeout=5000
                            )
                            logger.info("[DouyinUpload] ✅ 图文封面弹窗已出现")
                        except Exception:
                            logger.warning(f"[DouyinUpload] 等待封面弹窗超时: {e}")
                            return
                    else:
                        logger.warning(f"[DouyinUpload] 等待封面弹窗超时: {e}")
                        return

            # 图文模式：直接点击"确定"确认默认封面
            if is_image:
                try:
                    confirm_btn = page.locator(
                        "div.card-gkf5WW.full-q_Xr0F button.submit-eXWVUP"
                    ).first
                    if await confirm_btn.count() > 0 and await confirm_btn.is_visible():
                        await confirm_btn.click(timeout=5000)
                        logger.info("[DouyinUpload] ✅ 图文封面已点击确定")
                        await page.wait_for_timeout(500)
                        # 等待弹窗关闭
                        await self._wait_cover_modal_closed(page, timeout_ms=12000)
                        logger.info("[DouyinUpload] ✅ 图文封面弹窗已关闭")
                        return
                except Exception as img_err:
                    logger.warning(f"[DouyinUpload] 图文封面确定按钮点击失败: {img_err}")

            # 步骤3: 尝试点击"设置竖封面"（如果有）
            try:
                await page.click('text="设置竖封面"', timeout=3000)
                logger.info("[DouyinUpload] ✅ 已点击'设置竖封面'")
            except Exception:
                pass

            # 步骤4: 上传自定义封面（如果提供）
            if thumbnail_path:
                logger.info(f"[DouyinUpload] 正在上传自定义封面: {thumbnail_path}")
                await page.wait_for_timeout(500)
                await page.locator("div[class^='semi-upload upload'] >> input.semi-upload-hidden-input").set_input_files(thumbnail_path)
                await page.wait_for_timeout(800)
                logger.info("[DouyinUpload] ✅ 已上传自定义封面")

            # 步骤5: 等待并点击完成按钮（使用 JavaScript evaluate）
            try:
                logger.info("[DouyinUpload] 等待完成按钮可用...")

                # 等待完成按钮出现且可用
                await page.wait_for_function("""
                () => {
                    const btn1 = document.getElementsByClassName("semi-button semi-button-primary semi-button-light primary-RstHX_")[0];
                    const btn2 = document.getElementsByClassName("semi-button semi-button-primary semi-button-light secondary-zU1YLr")[0];

                    const checkBtn = (btn) => {
                        if (!btn) return false;
                        const text = btn.innerText?.trim();
                        const style = window.getComputedStyle(btn);
                        return text === '完成' &&
                               !btn.className.includes('disabled') &&
                               style.display !== 'none' &&
                               style.visibility !== 'hidden' &&
                               btn.offsetParent !== null;
                    };

                    return checkBtn(btn1) || checkBtn(btn2);
                }
                """, timeout=15000)

                logger.info("[DouyinUpload] ✅ 完成按钮已可用")

                # 点击完成按钮
                clicked = await page.evaluate("""
                () => {
                    // 优先尝试 primary (竖屏)
                    const btn1 = document.getElementsByClassName("semi-button semi-button-primary semi-button-light primary-RstHX_")[0];
                    if (btn1 && btn1.innerText?.trim() === '完成' &&
                        !btn1.className.includes('disabled') &&
                        btn1.offsetParent !== null) {
                        btn1.click();
                        return 'primary-RstHX_';
                    }

                    // 尝试 secondary (横屏)
                    const btn2 = document.getElementsByClassName("semi-button semi-button-primary semi-button-light secondary-zU1YLr")[0];
                    if (btn2 && btn2.innerText?.trim() === '完成' &&
                        !btn2.className.includes('disabled') &&
                        btn2.offsetParent !== null) {
                        btn2.click();
                        return 'secondary-zU1YLr';
                    }

                    return null;
                }
                """)

                if clicked:
                    logger.info(f"[DouyinUpload] ✅ 已点击完成按钮: {clicked}")
                    await page.wait_for_timeout(500)
                    await self._dismiss_blocking_overlays(page)
                else:
                    logger.warning("[DouyinUpload] 未找到可用的完成按钮")

            except Exception as e:
                logger.warning(f"[DouyinUpload] 完成按钮点击失败: {e}")

            # 步骤6: 等待弹窗关闭
            try:
                await self._dismiss_blocking_overlays(page)
                await self._wait_cover_modal_closed(page, timeout_ms=12000)
                logger.info("[DouyinUpload] ✅ 封面弹窗已关闭")
            except Exception:
                await self._debug_dump(page, "douyin_cover_modal_stuck")
                raise

            logger.info("[DouyinUpload] ✅ 封面设置完成")
            return

        except Exception as e:
            logger.warning(f"[DouyinUpload] 封面设置流程失败，跳过封面设置: {e}")
            return

    async def _check_and_handle_verification(
        self,
        page: Page,
        account_id: str,
        *,
        account_name: Optional[str] = None,
        task_title: Optional[str] = None,
    ):
        """检查并处理短信或交互式安全验证。"""
        try:
            await self._handle_verification_if_present(
                page,
                account_id,
                account_name=account_name,
                task_title=task_title,
            )
        except Exception as e:
            logger.error(f"[DouyinUpload] 验证码处理失败: {e}")
            raise

    def _verification_scopes(self, page: Page) -> list:
        scopes = [page]
        try:
            scopes.extend(frame for frame in page.frames if frame != page.main_frame)
        except Exception:
            pass
        return scopes

    async def _detect_verification_challenge(self, page: Page) -> Optional[Dict[str, Any]]:
        sms_selectors = (
            "text=接收短信验证码",
            "text=请输入验证码",
            "text=获取验证码",
            "input[placeholder*='验证码']",
            "input[aria-label*='验证码']",
            "#uc-second-verify",
        )
        interactive_selectors = (
            "text=安全验证",
            "text=请完成验证",
            "text=拖动滑块",
            "text=滑块验证",
            "text=图形验证",
            "text=设备验证",
            "text=验证身份",
            "text=完成下方验证",
            "[id*='captcha']",
            "[class*='captcha']",
            "[id*='verify-wrap']",
            "[class*='verify-container']",
            "iframe[src*='verify']",
            "iframe[src*='captcha']",
            "iframe[src*='challenge']",
        )

        for scope in self._verification_scopes(page):
            for selector in sms_selectors:
                try:
                    loc = scope.locator(selector).first
                    if await loc.count() > 0 and await loc.is_visible(timeout=250):
                        return {"type": "sms", "scope": scope, "selector": selector}
                except Exception:
                    continue

        for scope in self._verification_scopes(page):
            for selector in interactive_selectors:
                try:
                    loc = scope.locator(selector).first
                    if await loc.count() > 0 and await loc.is_visible(timeout=250):
                        return {"type": "manual", "scope": scope, "selector": selector}
                except Exception:
                    continue
        return None

    async def _handle_verification_if_present(
        self,
        page: Page,
        account_id: str,
        *,
        account_name: Optional[str] = None,
        task_title: Optional[str] = None,
    ) -> bool:
        challenge = await self._detect_verification_challenge(page)
        if not challenge:
            return False

        logger.warning(
            f"[DouyinUpload] 检测到{challenge['type']}验证: {challenge.get('selector')}"
        )
        if challenge["type"] == "sms":
            await self._wait_for_manual_sms_verification(
                page,
                account_id,
                account_name=account_name,
                task_title=task_title,
                scope=challenge.get("scope"),
                timeout=180,
            )
        else:
            await self._wait_for_manual_interactive_verification(
                page,
                account_id,
                account_name=account_name,
                task_title=task_title,
                timeout=180,
            )
        return True

    async def _has_sms_verification_modal(self, page: Page) -> bool:
        challenge = await self._detect_verification_challenge(page)
        return bool(challenge and challenge.get("type") == "sms")

    async def _click_sms_code_button(self, scope) -> bool:
        """点击抖音短信弹窗里的“获取验证码”。"""
        for selector in ("button:has-text('获取验证码')", "text=获取验证码"):
            try:
                btn = scope.locator(selector).first
                if await btn.count() > 0 and await btn.is_visible(timeout=1000):
                    if await btn.is_enabled():
                        await btn.click(timeout=2000)
                        logger.info("[DouyinUpload] 已点击获取验证码")
                        return True
            except Exception as e:
                logger.warning(f"[DouyinUpload] 点击获取验证码失败（继续等待人工输入）: {e}")
        return False

    async def _submit_sms_verification_code(self, page: Page, code: str, scope=None) -> bool:
        """把前端提交的短信验证码写回抖音页面，并点击验证。"""
        target = scope or page
        input_selectors = [
            "input[placeholder*='验证码']",
            "input[aria-label*='验证码']",
            "input[type='text'][maxlength='6']",
            ".semi-input[placeholder*='验证码']",
        ]
        for selector in input_selectors:
            try:
                field = target.locator(selector).first
                if await field.count() > 0 and await field.is_visible(timeout=1000):
                    await field.click(timeout=2000)
                    await field.fill("")
                    await field.type(code, timeout=3000)
                    await target.evaluate(
                        """(selector) => {
                            const input = document.querySelector(selector);
                            if (!input) return;
                            input.dispatchEvent(new Event('input', { bubbles: true }));
                            input.dispatchEvent(new Event('change', { bubbles: true }));
                            input.dispatchEvent(new KeyboardEvent('keyup', { bubbles: true, key: '6' }));
                        }""",
                        selector,
                    )
                    logger.info(f"[DouyinUpload] 已回填短信验证码: {selector}")
                    break
            except Exception:
                continue
        else:
            logger.error("[DouyinUpload] 未找到短信验证码输入框")
            return False

        await page.wait_for_timeout(500)

        # 抖音二次验证弹窗的“验证”不是标准 button，而是 div.uc-ui-button。
        # 先按真实 DOM 结构点击，避免只把验证码填进去但没有提交。
        try:
            clicked = await target.evaluate(
                """() => {
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== 'none' &&
                            style.visibility !== 'hidden' &&
                            rect.width > 0 &&
                            rect.height > 0;
                    };
                    const candidates = Array.from(document.querySelectorAll(
                        '#uc-second-verify .uc-ui-button, #uc-second-verify [class*="button"], button'
                    ));
                    const target = candidates.find((el) =>
                        visible(el) &&
                        /验证|提交|确定/.test((el.innerText || el.textContent || '').trim()) &&
                        !/取消|返回|重新发送/.test((el.innerText || el.textContent || '').trim())
                    );
                    if (!target) return false;
                    target.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }));
                    target.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true }));
                    target.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
                    return true;
                }"""
            )
            if clicked:
                logger.info("[DouyinUpload] 已点击验证码提交按钮: js-uc-ui-button")
                return True
        except Exception as e:
            logger.warning(f"[DouyinUpload] JS 点击验证码提交按钮失败，尝试 locator: {e}")

        for selector in (
            "#uc-second-verify .uc-ui-verify_sms-verify_button:has-text('验证')",
            "#uc-second-verify .uc-ui-button:has-text('验证')",
            "button:has-text('验证')",
            "button:has-text('提交')",
            "button:has-text('确定')",
        ):
            try:
                btn = target.locator(selector).first
                if await btn.count() > 0 and await btn.is_visible(timeout=1000):
                    await btn.click(timeout=3000)
                    logger.info(f"[DouyinUpload] 已点击验证码提交按钮: {selector}")
                    return True
            except Exception:
                continue

        logger.warning("[DouyinUpload] 未找到验证码提交按钮，已仅回填验证码")
        return True

    async def _wait_for_manual_sms_verification(
        self,
        page: Page,
        account_id: str,
        *,
        account_name: Optional[str] = None,
        task_title: Optional[str] = None,
        timeout: int = 180,
        scope=None,
    ) -> None:
        """
        短信验证码需要人工输入：无头浏览器自动点击获取验证码，
        前端弹出输入框收集验证码，再回填到当前无头页面。
        """
        from platforms.verification import verification_manager

        display_name = account_name or account_id
        logger.warning(
            f"[DouyinUpload] 账号 {display_name} 需要短信验证码，请在系统弹窗中输入验证码。"
        )
        await self._save_page_snapshot(page, "douyin_sms_verification_required")

        await self._click_sms_code_button(scope or page)

        verification_manager.request_verification(
            account_id=account_id,
            platform=self.platform_code,
            account_name=display_name,
            task_title=task_title,
            message=f"抖音账号「{display_name}」发布需要短信验证码，请输入收到的 6 位验证码。",
            code_length=6,
            verification_type="otp",
        )

        code = await verification_manager.wait_for_code(account_id, timeout=timeout)
        if not code:
            await self._debug_dump(page, "douyin_sms_verification_timeout")
            raise TimeoutError(f"[DouyinUpload] SMS_VERIFICATION_FAILED: 等待账号 {display_name} 的短信验证码超时（{timeout}s）")

        code = str(code).strip()
        if not code:
            raise TimeoutError(f"[DouyinUpload] SMS_VERIFICATION_FAILED: 账号 {display_name} 提交的短信验证码为空")

        current_challenge = await self._detect_verification_challenge(page)
        current_scope = (
            current_challenge.get("scope")
            if current_challenge and current_challenge.get("type") == "sms"
            else scope
        )
        if not await self._submit_sms_verification_code(page, code, scope=current_scope):
            await self._debug_dump(page, "douyin_sms_verification_submit_failed")
            raise RuntimeError("[DouyinUpload] SMS_VERIFICATION_FAILED: 回填短信验证码失败")

        start = time.monotonic()
        while time.monotonic() - start < 60:
            if self._is_publish_success_url(page.url):
                logger.info("[DouyinUpload] 验证后已进入作品管理页")
                return

            if await self._has_publish_success_signal(page):
                logger.info("[DouyinUpload] 验证后检测到发布成功文案")
                return

            if not await self._has_sms_verification_modal(page):
                logger.info("[DouyinUpload] 验证码弹窗已关闭，继续发布流程")
                await page.wait_for_timeout(1500)
                return

            await page.wait_for_timeout(1000)

        await self._debug_dump(page, "douyin_sms_verification_submit_timeout")
        raise TimeoutError("[DouyinUpload] SMS_VERIFICATION_FAILED: 短信验证码提交后弹窗仍未关闭（60s）")

    async def _wait_for_manual_interactive_verification(
        self,
        page: Page,
        account_id: str,
        *,
        account_name: Optional[str] = None,
        task_title: Optional[str] = None,
        timeout: int = 180,
    ) -> None:
        """通知系统弹窗，并等待用户在可视发布浏览器中完成安全验证。"""
        from platforms.verification import verification_manager

        display_name = account_name or account_id
        evidence = await self._save_page_snapshot(page, "douyin_manual_verification_required")
        try:
            await page.bring_to_front()
        except Exception:
            pass

        verification_manager.request_verification(
            account_id=account_id,
            platform=self.platform_code,
            account_name=display_name,
            task_title=task_title,
            message=(
                f"抖音账号「{display_name}」发布触发安全验证。"
                "请切换到抖音发布浏览器，完成人工验证后返回系统。"
            ),
            code_length=0,
            verification_type="manual",
        )

        started = time.monotonic()
        try:
            while time.monotonic() - started < timeout:
                if self._is_publish_success_url(page.url) or await self._has_publish_success_signal(page):
                    return

                challenge = await self._detect_verification_challenge(page)
                if not challenge:
                    logger.info("[DouyinUpload] 人工安全验证已完成，继续发布流程")
                    await page.wait_for_timeout(1000)
                    return
                if challenge.get("type") == "sms":
                    verification_manager.clear_event(account_id)
                    await self._wait_for_manual_sms_verification(
                        page,
                        account_id,
                        account_name=account_name,
                        task_title=task_title,
                        timeout=max(1, timeout - int(time.monotonic() - started)),
                        scope=challenge.get("scope"),
                    )
                    return
                await page.wait_for_timeout(1000)
        finally:
            verification_manager.clear_event(account_id)

        await self._debug_dump(page, "douyin_manual_verification_timeout")
        screenshot = evidence.get("screenshot") or ""
        raise TimeoutError(
            f"[DouyinUpload] MANUAL_VERIFICATION_FAILED: 等待人工安全验证超时（{timeout}s）"
            f"; screenshot={screenshot}"
        )
    
    async def _wait_for_upload_page(self, page: Page):
        """等待进入视频发布页面"""
        start = time.monotonic()
        while True:
            if time.monotonic() - start > 30:
                await self._debug_dump(page, "douyin_wait_publish_page_timeout")
                raise TimeoutError("进入抖音发布页面超时（30s），可能页面改版或被拦截")

            # 检查 URL 是否匹配
            current_url = page.url
            if "creator.douyin.com/creator-micro/content/publish" in current_url or \
               "creator.douyin.com/creator-micro/content/post/video" in current_url:
                logger.info(f"[DouyinUpload] 已进入发布页面: {current_url}")
                break

            # 或者检查页面上是否已有标题输入框（说明已经进入发布页面）
            try:
                title_input = page.locator('input[placeholder*="填写作品标题"]').first
                if await title_input.count() > 0 and await title_input.is_visible():
                    logger.info(f"[DouyinUpload] 检测到标题输入框，已进入发布页面: {current_url}")
                    break
            except:
                pass

            # 图文页面检测
            try:
                if await page.locator('button:has-text("发布")').first.count() > 0:
                    logger.info(f"[DouyinUpload] 检测到发布按钮，已进入发布页面: {current_url}")
                    break
            except:
                pass

            await asyncio.sleep(0.5)

    def _compose_image_caption(self, title: str, description: str, tags: list) -> str:
        parts = []
        clean_title = (title or "").strip()
        if clean_title:
            parts.append(clean_title)

        clean_description = (description or "").strip()
        if clean_title:
            while clean_description.startswith(clean_title):
                clean_description = clean_description[len(clean_title):].lstrip(" \t\r\n")
        for tag in tags or []:
            tag_text = str(tag).strip().lstrip("#")
            if tag_text:
                clean_description = re.sub(
                    rf"(?<!\S)#{re.escape(tag_text)}(?=\s|$)",
                    " ",
                    clean_description,
                    flags=re.IGNORECASE,
                )
        clean_description = re.sub(r"\s+", " ", clean_description).strip()
        if clean_description:
            parts.append(clean_description)

        clean_tags = []
        seen = set()
        for tag in tags or []:
            tag_text = str(tag).strip().lstrip("#")
            if tag_text and tag_text.lower() not in seen:
                seen.add(tag_text.lower())
                clean_tags.append(f"#{tag_text}")
        if clean_tags:
            parts.append(" ".join(clean_tags))
        return "\n\n".join(parts).strip()

    async def _fill_image_caption(self, page: Page, title: str, description: str, tags: list) -> bool:
        caption = self._compose_image_caption(title, description, tags)
        if not caption:
            logger.warning("[DouyinUpload] 图文模式标题、正文和标签均为空，跳过文案填写")
            return True

        base_caption = self._compose_image_caption(title, description, [])
        expected_description = self._clean_video_description(title, description, tags or [])
        clean_tags = []
        seen = set()
        for tag in tags or []:
            tag_text = str(tag).strip().lstrip("#")
            tag_key = tag_text.lower()
            if not tag_text or tag_key in seen:
                continue
            seen.add(tag_key)
            base_caption = re.sub(
                rf"(?<!\S)#{re.escape(tag_text)}(?=\s|$)",
                " ",
                base_caption,
                flags=re.IGNORECASE,
            )
            clean_tags.append(tag_text)
        base_caption = re.sub(r"[ \t]+", " ", base_caption).strip()
        base_parts = [part.strip() for part in base_caption.splitlines() if part.strip()]

        selectors = [
            ".zone-container",
            "[contenteditable='true'][placeholder*='描述']",
            "[contenteditable='true'][placeholder*='标题']",
            "[contenteditable='true'][data-placeholder*='描述']",
            "[contenteditable='true'][data-placeholder*='标题']",
            "div[contenteditable='true']",
            "div[contenteditable]",
        ]

        for selector in selectors:
            try:
                candidates = page.locator(selector)
                count = await candidates.count()
                for idx in range(min(count, 8)):
                    zone = candidates.nth(idx)
                    if not await zone.is_visible():
                        continue

                    await zone.scroll_into_view_if_needed(timeout=3000)
                    await zone.click(timeout=3000)
                    await page.wait_for_timeout(200)
                    await page.keyboard.press("Control+KeyA")
                    await page.keyboard.press("Backspace")
                    # 抖音图文富文本框会错误处理一次性插入的多行文本，可能在正文前生成“*”。
                    # 按人工操作逐行输入，并通过 Enter 创建段落，避免把换行符直接写入编辑器。
                    for part_index, part in enumerate(base_parts):
                        if part_index > 0:
                            await zone.press("End")
                            await zone.press("Enter")
                        await page.keyboard.insert_text(part)
                    for tag_index, tag_text in enumerate(clean_tags, start=1):
                        if base_parts or tag_index > 1:
                            await zone.press("End")
                            await zone.press("Enter")
                        await page.keyboard.insert_text(f"#{tag_text}")
                        confirm_method = await self._confirm_topic(page, tag_text)
                        await page.keyboard.press("End")
                        await page.keyboard.press("Space")
                        logger.info(f"[DouyinUpload] 图文已确认标签 #{tag_text}: {confirm_method}")
                    await page.wait_for_timeout(500)
                    await zone.evaluate(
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
                        actual = await zone.inner_text(timeout=2000)
                    except Exception:
                        actual = await zone.text_content(timeout=2000) or ""

                    title_ok = (not title) or ((title or "").strip() in actual)
                    description_ok = (
                        not expected_description
                        or expected_description[:20] in actual
                    )
                    tag_ok = True
                    for tag in tags or []:
                        tag_text = str(tag).strip().lstrip("#")
                        if tag_text and tag_text not in actual:
                            tag_ok = False
                            break

                    if title_ok and description_ok and tag_ok:
                        logger.info(f"[DouyinUpload] 图文文案已填写并校验通过: selector={selector}, index={idx}")
                        return True

                    logger.warning(
                        f"[DouyinUpload] 图文文案写入未通过校验: selector={selector}, "
                        f"index={idx}, title_ok={title_ok}, description_ok={description_ok}, "
                        f"tag_ok={tag_ok}, actual={actual[:80]!r}"
                    )
            except Exception as e:
                logger.debug(f"[DouyinUpload] 图文文案选择器失败: {selector}, error={e}")
                continue

        await self._debug_dump(page, "douyin_image_caption_fill_failed")
        logger.error("[DouyinUpload] 图文文案填写失败：未找到可用文案输入框或写入后未生效")
        return False
    
    async def _fill_title_and_tags(
        self,
        page: Page,
        title: str,
        tags: list,
        enable_third_party: bool = True,
        content_type: str = "video",
        description: str = "",
    ):
        """填充标题、文案和标签

        视频模式：标题填独立标题框，文案和标签填“添加作品简介”文本框。
        图文模式：抖音没有独立标题框，标题和标签都写入同一个文案/描述框。
        """
        logger.info(f"[DouyinUpload] 填充标题和标签... content_type={content_type}")

        # 🆕 标签去重与数量限制（从旧版迁移）
        seen = set()
        normalized_tags = []
        max_tags = 0
        try:
            max_tags = int(os.getenv("DOUYIN_MAX_TAGS", "0"))
        except ValueError:
            max_tags = 0
        for t in tags or []:
            t = str(t).strip().lstrip("#")
            if not t or t in seen:
                continue
            seen.add(t)
            normalized_tags.append(t)
            if max_tags > 0 and len(normalized_tags) >= max_tags:
                break

        logger.info(f"[DouyinUpload] 标签已去重: {len(tags)} -> {len(normalized_tags)} 个")

        desired_title = (title or "").strip()
        is_image = content_type == "image"

        # ---------------- 图文模式：标题+标签统一写入文案框 ----------------
        if is_image:
            ok = await self._fill_image_caption(page, desired_title, description, normalized_tags)
            if not ok:
                raise RuntimeError("抖音图文文案填写失败，已停止发布以避免无标题/无标签作品")

            if enable_third_party:
                await self._enable_third_party_sync(page)
            return

        # ---------------- 视频模式：标题填独立框，文案和话题填同一个描述框 ----------------
        await self._fill_title_best_effort(page, desired_title)

        description_value = self._clean_video_description(
            desired_title,
            description,
            normalized_tags,
        )

        try:
            editor, editor_selector = await self._find_video_description_editor(page)
            if editor is not None:
                await editor.scroll_into_view_if_needed(timeout=3000)
                await editor.click(timeout=3000)
                await page.wait_for_timeout(200)

                # 先清空旧内容，再按“文案 -> 标签”写入同一个简介框。
                await page.keyboard.press("Control+KeyA")
                await page.keyboard.press("Backspace")
                await page.wait_for_timeout(100)

                if description_value:
                    await page.keyboard.insert_text(description_value)
                    await page.keyboard.press("End")
                    await page.keyboard.press("Enter")

                # 逐个输入标签并点击第一条平台联想，确保保存为正式话题。
                for idx, tag in enumerate(normalized_tags):
                    await page.keyboard.insert_text(f"#{tag}")
                    confirm_method = await self._confirm_topic(page, tag)
                    await page.keyboard.press("End")
                    await page.keyboard.press("Space")
                    await page.wait_for_timeout(150)

                    logger.info(
                        f"[DouyinUpload] 已添加标签 {idx+1}/{len(normalized_tags)}: "
                        f"#{tag} ({confirm_method})"
                    )

                logger.info(
                    f"[DouyinUpload] 文案和标签已写入同一描述框: "
                    f"selector={editor_selector}, description={bool(description_value)}, "
                    f"tags={len(normalized_tags)}"
                )
            else:
                await self._debug_dump(page, "douyin_video_description_missing")
                raise RuntimeError("抖音视频描述框未找到")
        except Exception as e:
            logger.error(f"[DouyinUpload] 填充标签失败: {e}")
            raise

        # 🆕 第三方平台同步（头条/西瓜）（从旧版迁移）
        if enable_third_party:
            await self._enable_third_party_sync(page)

    async def _set_music(self, page: Page, music: Dict[str, Any]) -> Dict[str, Any]:
        """Use the exact song from its original source and verify the form."""
        from platforms.douyin.music import select_music_from_source
        try:
            evidence = await select_music_from_source(page, music)
            logger.info(f"[DouyinUpload] 已确认挂载背景音乐: id={evidence['music_id']}, source={evidence['source']}")
            return evidence
        except Exception as exc:
            logger.error(f"[DouyinUpload] 选择背景音乐失败: {exc}")
            raise

    @staticmethod
    def _clean_video_description(title: str, description: str, tags: list) -> str:
        """移除旧任务中已嵌入的标题/话题，避免再次组合造成重复。"""
        value = str(description or "").strip()
        title_value = str(title or "").strip()
        if title_value:
            while value.startswith(title_value):
                value = value[len(title_value):].lstrip(" \t\r\n")
        for tag in tags or []:
            tag_value = str(tag).strip().lstrip("#")
            if tag_value:
                value = re.sub(
                    rf"(?<!\S)#{re.escape(tag_value)}(?=\s|$)",
                    " ",
                    value,
                    flags=re.IGNORECASE,
                )
        return re.sub(r"[ \t]+", " ", value).strip()

    async def _click_first_topic_suggestion(self, page: Page, timeout_ms: int = 3000) -> bool:
        selectors = (
            ".topic-item",
            ".topic-list-item",
            "[class*='topic-item']",
            "[class*='topicItem']",
            "[class*='suggest'] [role='option']",
            "[role='listbox'] [role='option']",
        )
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            for selector in selectors:
                try:
                    candidates = page.locator(selector)
                    for index in range(min(await candidates.count(), 5)):
                        candidate = candidates.nth(index)
                        if await candidate.is_visible(timeout=200):
                            await candidate.click(timeout=1500)
                            await page.wait_for_timeout(250)
                            return True
                except Exception:
                    continue
            await page.wait_for_timeout(150)
        return False

    async def _confirm_topic(self, page: Page, tag: str, timeout_ms: int = 1200) -> str:
        """Confirm a typed topic; current creator UI also accepts Enter."""
        await page.wait_for_timeout(350)
        if await self._click_first_topic_suggestion(page, timeout_ms=timeout_ms):
            return "suggestion"
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(350)
        logger.info(f"[DouyinUpload] 标签 #{tag} 未检测到可点联想，已按 Enter 确认")
        return "enter"

    async def _wait_for_video_upload(self, page: Page):
        """等待视频上传完成"""
        start = time.monotonic()
        while True:
            try:
                count = await page.locator('[class^="long-card"] div:has-text("重新上传")').count()
                if count > 0:
                    logger.info("[DouyinUpload] 视频上传完成")
                    break
                # 图文上传完成标志
                if await page.locator('text="清空并重新上传"').count() > 0:
                    logger.info("[DouyinUpload] 图片上传完成 - 清空并重新上传")
                    break
                # 图文：检查封面设置按钮，出现说明上传完成
                if await page.locator('text="封面设置"').count() > 0:
                    logger.info("[DouyinUpload] 图片上传完成 - 封面设置")
                    break
                if time.monotonic() - start > 60 * 20:
                    await self._debug_dump(page, "douyin_upload_timeout")
                    raise TimeoutError("抖音上传超时（20min），请检查网络/页面状态")
                logger.info("[DouyinUpload] 正在上传视频...")
                await asyncio.sleep(2)
            except:
                await asyncio.sleep(2)
    
    async def _set_thumbnail(self, page: Page, thumbnail_path: str):
        """设置视频封面"""
        logger.info("[DouyinUpload] 设置视频封面...")
        await page.click('text="选择封面"')
        await page.wait_for_selector("div.dy-creator-content-modal")
        await page.click('text="设置竖封面"')
        await page.wait_for_timeout(2000)
        await page.locator("div[class^='semi-upload upload'] >> input.semi-upload-hidden-input").set_input_files(thumbnail_path)
        await page.wait_for_timeout(2000)
        await page.locator("div#tooltip-container button:visible:has-text('完成')").click()
        logger.info("[DouyinUpload] 封面设置完成")
    
    async def _set_product_link(self, page: Page, product_link: str, product_title: str):
        """
        设置商品链接（完整实现）
        从旧版 uploader/douyin_uploader/main.py 迁移
        """
        logger.info("[DouyinUpload] 正在设置商品链接...")
        await page.wait_for_timeout(2000)
        try:
            # 定位"添加标签"文本，然后向上导航到容器，再找到下拉框
            await page.wait_for_selector('text=添加标签', timeout=10000)
            dropdown = page.get_by_text('添加标签').locator("..").locator("..").locator("..").locator(".semi-select").first
            if not await dropdown.count():
                logger.error("[DouyinUpload] 未找到标签下拉框")
                return False

            logger.info("[DouyinUpload] 找到标签下拉框，准备选择'购物车'")
            await dropdown.click()

            # 等待下拉选项出现
            await page.wait_for_selector('[role="listbox"]', timeout=5000)

            # 选择"购物车"选项
            await page.locator('[role="option"]:has-text("购物车")').click()
            logger.info("[DouyinUpload] 成功选择'购物车'")

            # 输入商品链接
            await page.wait_for_selector('input[placeholder="粘贴商品链接"]', timeout=5000)
            input_field = page.locator('input[placeholder="粘贴商品链接"]')
            await input_field.fill(product_link)
            logger.info(f"[DouyinUpload] 已输入商品链接: {product_link}")

            # 点击"添加链接"按钮
            add_button = page.locator('span:has-text("添加链接")')
            button_class = await add_button.get_attribute('class')
            if 'disable' in button_class:
                logger.error("[DouyinUpload] '添加链接'按钮不可用")
                return False

            await add_button.click()
            logger.info("[DouyinUpload] 成功点击'添加链接'按钮")

            # 检查链接是否有效
            await page.wait_for_timeout(2000)
            error_modal = page.locator('text=未搜索到对应商品')
            if await error_modal.count():
                confirm_button = page.locator('button:has-text("确定")')
                await confirm_button.click()
                logger.error("[DouyinUpload] 商品链接无效")
                return False

            # 填写商品短标题
            if not await self._handle_product_dialog(page, product_title):
                return False

            logger.info("[DouyinUpload] 成功设置商品链接")
            return True
        except Exception as e:
            logger.error(f"[DouyinUpload] 设置商品链接时出错: {str(e)}")
            return False

    async def _handle_product_dialog(self, page: Page, product_title: str):
        """
        处理商品编辑弹窗
        从旧版 uploader/douyin_uploader/main.py 迁移
        """
        logger.info("[DouyinUpload] 处理商品编辑弹窗...")
        await page.wait_for_timeout(2000)

        try:
            await page.wait_for_selector('input[placeholder="请输入商品短标题"]', timeout=10000)
            short_title_input = page.locator('input[placeholder="请输入商品短标题"]')
            if not await short_title_input.count():
                logger.error("[DouyinUpload] 未找到商品短标题输入框")
                return False

            # 商品短标题最多10个字符
            product_title = product_title[:10]
            await short_title_input.fill(product_title)
            logger.info(f"[DouyinUpload] 已填写商品短标题: {product_title}")

            # 等待界面响应
            await page.wait_for_timeout(1000)

            # 检查"完成编辑"按钮状态
            finish_button = page.locator('button:has-text("完成编辑")')
            button_classes = await finish_button.get_attribute('class')

            if 'disabled' not in button_classes:
                await finish_button.click()
                logger.info("[DouyinUpload] 成功点击'完成编辑'按钮")

                # 等待对话框关闭
                await page.wait_for_selector('.semi-modal-content', state='hidden', timeout=5000)
                return True
            else:
                logger.error("[DouyinUpload] '完成编辑'按钮处于禁用状态，尝试关闭对话框")
                # 如果按钮禁用，尝试点击取消或关闭按钮
                cancel_button = page.locator('button:has-text("取消")')
                if await cancel_button.count():
                    await cancel_button.click()
                else:
                    # 点击右上角的关闭按钮
                    close_button = page.locator('.semi-modal-close')
                    await close_button.click()

                await page.wait_for_selector('.semi-modal-content', state='hidden', timeout=5000)
                return False
        except Exception as e:
            logger.error(f"[DouyinUpload] 处理商品编辑弹窗失败: {e}")
            return False

    async def _set_location(self, page: Page, location: str):
        """
        设置地理位置（POI）
        从旧版 uploader/douyin_uploader/main.py 迁移
        """
        if not location:
            return

        logger.info(f"[DouyinUpload] 正在设置地理位置: {location}")
        try:
            await page.locator('div.semi-select span:has-text("输入地理位置")').click()
            await page.keyboard.press("Backspace")
            await page.wait_for_timeout(2000)
            await page.keyboard.type(location)
            await page.wait_for_selector('div[role="listbox"] [role="option"]', timeout=5000)
            await page.locator('div[role="listbox"] [role="option"]').first.click()
            logger.info(f"[DouyinUpload] 成功设置地理位置: {location}")
        except Exception as e:
            logger.warning(f"[DouyinUpload] 设置地理位置失败（忽略继续）: {e}")
    
    async def _set_schedule_time(self, page: Page, publish_date: datetime):
        """设置定时发布"""
        label_element = page.locator("[class^='radio']:has-text('定时发布')")
        await label_element.click()
        await asyncio.sleep(1)
        
        publish_date_hour = publish_date.strftime("%Y-%m-%d %H:%M")
        await page.locator('.semi-input[placeholder="日期和时间"]').click()
        await page.keyboard.press("Control+KeyA")
        await page.keyboard.type(str(publish_date_hour))
        await page.keyboard.press("Enter")
        await asyncio.sleep(1)

    async def _publish_video(
        self,
        page: Page,
        thumbnail_path: Optional[str] = None,
        *,
        account_id: str = "unknown",
        account_name: Optional[str] = None,
        task_title: Optional[str] = None,
        cover_aspect_ratio: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """点击发布按钮"""
        logger.info("[DouyinUpload] 准备点击发布按钮...")
        await self._dismiss_blocking_overlays(page)
        # 检查点③-预检：点提交前先看是否已取消（省掉最长 60 秒的无谓等待）
        raise_if_cancelled(task_id, stage="准备点击发布按钮前")
        # 等待发布按钮可用
        max_wait = 60
        start = time.monotonic()

        while time.monotonic() - start < max_wait:
            try:
                if await self._handle_verification_if_present(
                    page,
                    account_id,
                    account_name=account_name,
                    task_title=task_title,
                ):
                    start = time.monotonic()
                    continue

                publish_button = page.get_by_role("button", name="发布", exact=True).first

                if await publish_button.count() and await publish_button.is_visible():
                    try:
                        if await publish_button.is_enabled():
                            # 检查点③：真正提交前的最后一刻。此处之后视频已发往平台，无法撤回
                            begin_publish_submission("点击抖音发布按钮前", task_id)
                            await publish_button.click(timeout=5000)
                            logger.info("[DouyinUpload] 已点击发布按钮，等待跳转...")

                            verification_handled = False
                            post_click_deadline = time.monotonic() + 15
                            while time.monotonic() < post_click_deadline:
                                if self._is_publish_success_url(page.url):
                                    logger.info("[DouyinUpload] ✅ 视频发布成功")
                                    evidence = await self._save_page_snapshot(page, "douyin_publish_success")
                                    evidence["confirmation"] = "manage_url"
                                    return evidence

                                if await self._handle_verification_if_present(
                                    page,
                                    account_id,
                                    account_name=account_name,
                                    task_title=task_title,
                                ):
                                    verification_handled = True
                                    if self._is_publish_success_url(page.url):
                                        logger.info("[DouyinUpload] ✅ 验证后视频发布成功")
                                        evidence = await self._save_page_snapshot(page, "douyin_publish_success")
                                        evidence["confirmation"] = "verification_then_manage_url"
                                        return evidence
                                    start = time.monotonic()
                                    break
                                await page.wait_for_timeout(500)

                            if verification_handled:
                                continue

                            # 可能已经发布成功但URL不匹配，检查页面内容
                            if self._is_publish_success_url(page.url):
                                logger.info("[DouyinUpload] ✅ 视频发布成功（通过URL检测）")
                                evidence = await self._save_page_snapshot(page, "douyin_publish_success")
                                evidence["confirmation"] = "success_url"
                                return evidence
                            if await self._has_publish_success_signal(page):
                                logger.info("[DouyinUpload] ✅ 视频发布成功（通过页面文本检测）")
                                evidence = await self._save_page_snapshot(page, "douyin_publish_success")
                                evidence["confirmation"] = "success_text"
                                return evidence
                            logger.warning("[DouyinUpload] 发布后未检测到跳转，继续等待...")
                    except TaskCancelled:
                        raise
                    except Exception as e:
                        message = str(e) or repr(e)
                        if any(marker in message for marker in (
                            "SMS_VERIFICATION_FAILED",
                            "MANUAL_VERIFICATION_FAILED",
                            "VERIFICATION_EVENT_DELIVERY_FAILED",
                            "短信验证码",
                            "安全验证",
                            "验证码",
                        )):
                            raise
                        logger.debug(f"[DouyinUpload] 发布按钮不可用: {e}")

                await asyncio.sleep(1)
            except TaskCancelled:
                raise
            except Exception as e:
                message = str(e) or repr(e)
                if any(marker in message for marker in (
                    "SMS_VERIFICATION_FAILED",
                    "MANUAL_VERIFICATION_FAILED",
                    "VERIFICATION_EVENT_DELIVERY_FAILED",
                    "短信验证码",
                    "安全验证",
                    "验证码",
                )):
                    raise
                logger.debug(f"[DouyinUpload] 等待发布按钮: {e}")
                await asyncio.sleep(1)

        # 超时
        await self._debug_dump(page, "douyin_publish_timeout")
        raise TimeoutError("[DouyinUpload] 点击发布按钮超时（60s）")

    def _is_publish_success_url(self, url: str) -> bool:
        """只把明确的作品管理/成功页当作发布成功，避免发布页 content/post 误判。"""
        normalized = (url or "").lower()
        success_markers = (
            "/creator-micro/content/manage",
            "/creator-micro/content/success",
            "/creator-micro/creator/manage",
        )
        # 图文发布成功后回到首页（URL 不含 /creator-micro 子路径）
        if "creator.douyin.com" in normalized and "/creator-micro" not in normalized:
            return True
        return any(marker in normalized for marker in success_markers)

    async def _has_publish_success_signal(self, page: Page) -> bool:
        """检查页面是否出现明确发布成功文案。"""
        try:
            text = await page.evaluate("() => document.body ? document.body.innerText : ''")
        except Exception:
            return False
        success_texts = (
            "发布成功",
            "作品发布成功",
            "作品提交成功",
            "发布完成",
            "定时发布成功",
        )
        return any(item in (text or "") for item in success_texts)


    async def _enable_third_party_sync(self, page: Page):
        """
        启用第三方平台同步（头条/西瓜）
        从旧版 uploader/douyin_uploader/main.py 迁移
        """
        try:
            # 第三方平台开关选择器
            third_part_element = '[class^="info"] > [class^="first-part"] div div.semi-switch'

            # 检测是否有第三方平台选项
            if await page.locator(third_part_element).count() == 0:
                logger.info("[DouyinUpload] 未找到第三方平台同步开关（可能账号未开通）")
                return

            # 检测是否已选中状态
            switch_classes = await page.eval_on_selector(third_part_element, 'div => div.className')
            if 'semi-switch-checked' not in switch_classes:
                logger.info("[DouyinUpload] 启用第三方平台同步（头条/西瓜）")
                await page.locator(third_part_element).locator('input.semi-switch-native-control').click()
                await page.wait_for_timeout(500)
            else:
                logger.info("[DouyinUpload] 第三方平台同步已启用")
        except Exception as e:
            logger.warning(f"[DouyinUpload] 第三方平台同步设置失败（忽略继续）: {e}")


# 全局实例
douyin_upload = DouyinUpload()
