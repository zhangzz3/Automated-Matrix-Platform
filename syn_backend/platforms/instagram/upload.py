"""Publish photos and Reels using Instagram's desktop composer."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import uuid4

from app_new.platforms.instagram import (
    INSTAGRAM_HOME_URL,
    inspect_instagram_session,
    instagram_session_user_id,
)
from myUtils.playwright_context_factory import create_context_with_policy
from myUtils.cancellation import begin_publish_submission
from platforms.base import BasePlatform
from platforms.path_utils import resolve_cookie_file, resolve_video_file
from utils.playwright_provider import async_playwright, TimeoutError as PlaywrightTimeout
from utils.runtime_paths import runtime_logs_dir
from .analytics import read_recent_posts
from .publish_state import PENDING, begin_attempt, get_attempt, mark_checked, match_new_post


CREATE_LABEL = re.compile(r"^(Create|New post|帖子|贴文|貼文|创建|建立|發佈貼文)$", re.I)
POST_LABEL = re.compile(r"^(Post|帖子|贴文|貼文)$", re.I)
PICK_LABEL = re.compile(r"^(Select from computer|从电脑中?选择|从电脑选取|从计算机中?选择|從電腦選擇|從電腦選取)$", re.I)
NEXT_LABEL = re.compile(r"^(Next|下一步|继续|繼續)$", re.I)
PHOTO_CROP_TITLE = re.compile(r"^(Crop|裁剪|裁切|剪裁)$", re.I)
PHOTO_EDIT_TITLE = re.compile(r"^(Edit|编辑|編輯)$", re.I)
CAPTION_LABEL = re.compile(r"^(Write a caption|Add a caption|添加配文|撰写配文|撰寫說明|新增說明)[.。…]*$", re.I)
SHARE_LABEL = re.compile(r"^(Share|分享|发布|發佈)$", re.I)
DISMISS_LABEL = re.compile(r"^(Not now|Maybe later|以后再说|稍后再说|稍後再說|暫時不要)$", re.I)
NOTIFICATION_TITLE = re.compile(r"^(Turn on Notifications|打开通知|开启通知|開啟通知)$", re.I)
REELS_NOTICE = re.compile(
    r"^(Video posts are now shared as reels|视频帖现在会以 Reels 的形式分享|"
    r"影片貼文現在會以 Reels 的形式分享)[.!。！]*$", re.I
)
REELS_NOTICE_CONFIRM = re.compile(r"^(OK|Got it|确定|確定)$", re.I)
SUCCESS_TEXT = re.compile(
    r"^(Your (?:post|reel) has been shared|已分享你的帖子|你的帖子已分享|帖子已分享|"
    r"已分享你的貼文|你的貼文已分享|貼文已分享|"
    r"(?:你的\s*)?Reels(?:\s*短片)?\s*已分享|已分享你的\s*Reels(?:\s*短片)?)[.!。！]*$", re.I
)
PHOTO_CONFIRM_TIMEOUT_MS = 65000
CAROUSEL_PUBLISH_PATH = "/api/v1/media/configure_sidecar/"


def _caption(title: str, description: str, tags: list) -> str:
    title = str(title or "").strip()
    description = str(description or "").strip()
    text = description if (
        description == title or description.startswith(f"{title}\n")
    ) else "\n".join(filter(None, (title, description)))
    present = {word.casefold() for word in re.findall(r"(?<!\w)#[\w]+", text)}
    hashtags = []
    for raw in tags or []:
        tag = str(raw or "").strip().lstrip("#")
        tag = re.sub(r"\s+", "_", tag)
        if tag and f"#{tag.casefold()}" not in present:
            hashtags.append(f"#{tag}")
            present.add(f"#{tag.casefold()}")
    return "\n".join(filter(None, (text, " ".join(hashtags))))


async def _confirmed_permalink(dialog) -> str:
    for href in await dialog.locator("a[href]").evaluate_all("(links) => links.map(link => link.href)"):
        url = urlsplit(href)
        if url.scheme == "https" and url.hostname in {"instagram.com", "www.instagram.com"}:
            if re.fullmatch(r"/(?:p|reel)/[A-Za-z0-9_-]+/?", url.path):
                return f"https://www.instagram.com{url.path.rstrip('/')}/"
    return ""


async def _read_carousel_receipt(responses, expected_uid):
    while True:
        response = await responses.get()
        if not response.ok:
            continue
        try:
            payload = await response.json()
        except Exception:
            continue
        if not isinstance(payload, dict) or payload.get("status") != "ok" or payload.get("error") or payload.get("errors"):
            continue
        media = payload.get("media")
        if not isinstance(media, dict):
            continue
        pk = str(media.get("pk") or "")
        if not re.fullmatch(r"[1-9][0-9]*", pk):
            continue
        owner = media.get("user")
        owner_id = owner.get("pk") if isinstance(owner, dict) else None
        if owner_id is not None and str(owner_id) != expected_uid:
            continue
        code = media.get("code")
        return pk, code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]+", code) else ""


async def _confirm_carousel_share(page, share, success, expected_uid):
    responses = asyncio.Queue()
    tasks = []

    def receive(response):
        url = urlsplit(response.url)
        if (url.scheme == "https" and url.hostname in {"www.instagram.com", "instagram.com"}
                and url.path == CAROUSEL_PUBLISH_PATH and response.request.method == "POST"):
            responses.put_nowait(response)

    page.on("response", receive)
    try:
        await share.click(timeout=10000)
        receipt = asyncio.create_task(_read_carousel_receipt(responses, expected_uid))
        confirmation = asyncio.create_task(success.first.wait_for(timeout=PHOTO_CONFIRM_TIMEOUT_MS))
        tasks = [receipt, confirmation]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if receipt in done:
            return receipt.result()
        confirmation.result()
        # A page confirmation can render while the response body is still being read.
        with suppress(asyncio.TimeoutError):
            return await asyncio.wait_for(asyncio.shield(receipt), timeout=1.5)
        return None
    finally:
        page.remove_listener("response", receive)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def _open_composer(page, dialog) -> None:
    # The notification prompt can render before the rest of the page finishes loading.
    for attempt in range(3):
        try:
            await page.goto(INSTAGRAM_HOME_URL, wait_until="commit", timeout=35000)
            break
        except Exception as exc:
            if not any(code in str(exc) for code in ("net::ERR_CONNECTION_CLOSED", "net::ERR_CONNECTION_RESET")):
                raise
            if attempt == 2:
                raise RuntimeError("Instagram 首页连续三次连接中断，请检查该账号的网络线路。素材尚未上传。") from exc
            await asyncio.sleep(2 ** attempt)
    create = page.get_by_role("img", name=CREATE_LABEL).or_(
        page.locator('svg[aria-label="帖子"], svg[aria-label="New post"], svg[aria-label="Create"]')
    ).filter(visible=True)
    notification = dialog.filter(has=page.get_by_text(NOTIFICATION_TITLE))
    later = notification.get_by_role("button", name=DISMISS_LABEL).filter(visible=True)
    await create.or_(later).first.wait_for(timeout=25000)

    if await later.is_visible():
        await later.click(timeout=5000)
        await later.wait_for(state="hidden", timeout=5000)

    try:
        await create.click(timeout=8000)
    except PlaywrightTimeout:
        # The prompt can also appear after the creation icon becomes visible.
        if not await later.is_visible():
            raise
        await later.click(timeout=5000)
        await later.wait_for(state="hidden", timeout=5000)
        await create.click(timeout=12000)


class InstagramPublishError(RuntimeError):
    def __init__(self, message, diagnostic):
        super().__init__(message)
        self.diagnostic = diagnostic


async def _diagnostic(page, stage, reason):
    details = {"stage": stage, "reason": reason}
    with suppress(Exception):
        alerts = page.get_by_role("alert").filter(visible=True)
        texts = await asyncio.wait_for(alerts.all_text_contents(), timeout=2)
        if texts:
            details["page_message"] = " ".join(" ".join(texts).split())[:240]
    with suppress(Exception):
        token = uuid4().hex
        directory = runtime_logs_dir() / "instagram-publish"
        directory.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=directory / f"{token}.png", timeout=3500)
        details["screenshot"] = token
    return details


async def check_post(context, account, task_id):
    attempt = get_attempt(task_id)
    if not attempt or attempt["payload"]["baseline"] is None:
        return None
    videos = await read_recent_posts(context, account, str(account["user_id"]))
    match = match_new_post(attempt, videos)
    if match:
        return {
            "success": True, "video_url": match["video_url"], "video_id": match["video_id"],
            "evidence": {"source": "instagram_profile_match", "publish_date": match["publish_date"]},
        }
    return None


async def _publish_from_page(
    page, context, expected_uid: str, paths: list[str], caption: str, *, content_type: str,
    task_id=None, task_data=None, account=None,
) -> dict:
    is_video = content_type == "video"
    stage = "打开创作入口"
    dialog = page.get_by_role("dialog")
    try:
        await _open_composer(page, dialog)

        stage = "选择视频" if is_video else "选择照片"
        pick = dialog.get_by_role("button", name=PICK_LABEL)
        if not await pick.is_visible():
            post = page.get_by_text(POST_LABEL).filter(visible=True)
            await pick.or_(post).first.wait_for(timeout=10000)
            if not await pick.is_visible():
                await post.click(timeout=5000)
        async with page.expect_file_chooser(timeout=10000) as file_dialog:
            await pick.click(timeout=8000)
        await (await file_dialog.value).set_files(paths, timeout=15000)

        next_button = dialog.get_by_role("button", name=NEXT_LABEL)
        caption_box = dialog.get_by_role("textbox", name=CAPTION_LABEL)
        if is_video:
            stage = "处理和编辑视频"
            editor = next_button.or_(caption_box).filter(visible=True)
            reels_confirm = dialog.filter(has=page.get_by_text(REELS_NOTICE)).get_by_role(
                "button", name=REELS_NOTICE_CONFIRM,
            ).filter(visible=True)
            await editor.or_(reels_confirm).first.wait_for(timeout=90000)
            if await reels_confirm.is_visible():
                await reels_confirm.click(timeout=8000)
            for _ in range(2):
                await editor.first.wait_for(timeout=45000)
                if await caption_box.is_visible():
                    break
                await next_button.click(timeout=8500)
        else:
            crop_next = dialog.filter(
                has=page.get_by_text(PHOTO_CROP_TITLE).filter(visible=True),
            ).get_by_role("button", name=NEXT_LABEL).filter(visible=True)
            edit_next = dialog.filter(
                has=page.get_by_text(PHOTO_EDIT_TITLE).filter(visible=True),
            ).get_by_role("button", name=NEXT_LABEL).filter(visible=True)
            after_crop = edit_next.or_(caption_box).filter(visible=True)

            stage = "等待照片进入裁剪页"
            await crop_next.or_(after_crop).first.wait_for(timeout=45000)
            if await crop_next.is_visible():
                stage = "确认照片裁剪"
                await crop_next.click(timeout=8500)
                # Both screens label their button "Next". Wait for the new screen.
                stage = "等待照片进入编辑页"
                await after_crop.first.wait_for(timeout=45000)
            if not await caption_box.is_visible() and await edit_next.is_visible():
                stage = "确认照片编辑"
                await edit_next.click(timeout=8500)

        stage = "填写配文"
        await caption_box.wait_for(timeout=15000)
        if caption:
            await caption_box.fill(caption, timeout=8000)
        share = dialog.get_by_role("button", name=SHARE_LABEL)
        await share.click(trial=True, timeout=10000)
        if instagram_session_user_id(await context.cookies(INSTAGRAM_HOME_URL)) != expected_uid:
            raise RuntimeError("Instagram 登录账号与任务账号不一致，已停止发布")
        url = urlsplit(page.url)
        if url.scheme != "https" or url.hostname not in {"instagram.com", "www.instagram.com"}:
            raise RuntimeError("Instagram 页面已跳转，已停止发布")
    except Exception as exc:
        status = None
        with suppress(Exception):
            status, _ = await inspect_instagram_session(page, context)
        diagnostic = await _diagnostic(page, stage, type(exc).__name__)
        if status == "verification":
            return {"captcha_required": True, "diagnostic": diagnostic,
                    "error": "Instagram 需要安全验证，请在账号管理中完成验证后重试"}
        if status == "login_required":
            raise InstagramPublishError("Instagram 登录已失效，请重新登录后重试", diagnostic) from exc
        message = str(exc) if type(exc) is RuntimeError else f"Instagram 发布停在「{stage}」，网页未就绪"
        raise InstagramPublishError(message, diagnostic) from exc

    if task_id:
        baseline = None
        if caption:
            with suppress(Exception):
                recent = await asyncio.wait_for(read_recent_posts(context, account, expected_uid), timeout=12)
                baseline = {video["video_id"] for video in recent}
        if instagram_session_user_id(await context.cookies(INSTAGRAM_HOME_URL)) != expected_uid:
            raise RuntimeError("Instagram 登录账号发生变化，请重新登录")
        begin_publish_submission("点击 Instagram 分享前", task_id)
        begin_attempt(task_id, task_data, caption, "reel" if is_video else "post", len(paths), baseline)
    else:
        begin_publish_submission("点击 Instagram 分享前")

    diagnostic = None
    confirmed = False
    permalink = ""
    receipt = None
    try:
        success = dialog.get_by_text(SUCCESS_TEXT).filter(visible=True)
        if not is_video and len(paths) > 1:
            receipt = await _confirm_carousel_share(page, share, success, expected_uid)
        else:
            await share.click(timeout=10000)
            await success.first.wait_for(timeout=180000 if is_video else PHOTO_CONFIRM_TIMEOUT_MS)
        confirmed = True
        if receipt and receipt[1]:
            permalink = f"{INSTAGRAM_HOME_URL}p/{receipt[1]}/"
        else:
            with suppress(Exception):
                permalink = await _confirmed_permalink(dialog)
    except Exception as exc:
        diagnostic = await _diagnostic(page, "等待 Instagram 分享确认", type(exc).__name__)

    if task_id and not permalink:
        with suppress(Exception):
            match = await asyncio.wait_for(check_post(context, account, task_id), timeout=15)
            if match:
                if receipt:
                    match["evidence"].update(source="instagram_carousel_receipt", media_id=receipt[0])
                return match
    if not confirmed:
        if task_id:
            mark_checked(task_id, diagnostic)
        return {
            "success": False, "status": PENDING, "diagnostic": diagnostic,
            "message": "已提交分享，等待核对 Instagram 作品",
        }
    return {
        "success": True,
        "message": "Instagram Reels 已发布" if is_video else "Instagram 图文已发布",
        "video_url": permalink,
        "video_id": urlsplit(permalink).path.strip("/").split("/")[-1] if permalink else "",
        "evidence": ({"source": "instagram_carousel_receipt", "media_id": receipt[0]}
                     if receipt else {"source": "instagram_share_confirmation"}),
    }


class InstagramUpload(BasePlatform):
    def __init__(self):
        super().__init__(platform_code=7, platform_name="Instagram")

    async def login(self, account_id: str, **kwargs) -> dict:
        raise NotImplementedError("请使用账号管理中的 Instagram 登录")

    async def upload(
        self, account_file: str, title: str, file_path: str, tags: list, *,
        description: str = "", content_type: str = "video", image_paths: list[str] | None = None,
        publish_date=None, account_id: str | None = None, user_id: str | None = None,
        proxy: dict | None = None, disable_proxy: bool = True, headless: bool = False, **kwargs,
    ) -> dict:
        if content_type not in {"image", "video"}:
            raise ValueError("Instagram 支持图文或视频")
        if publish_date not in (None, 0, "0", ""):
            raise ValueError("Instagram 当前支持立即发布")

        files = (image_paths or [file_path]) if content_type == "image" else [file_path]
        paths = [resolve_video_file(value) for value in files]
        if any(not Path(value).is_file() for value in paths):
            raise FileNotFoundError("Instagram 发布素材文件不存在")
        if not user_id:
            raise RuntimeError("Instagram 账号缺少平台 ID，请重新登录后重试")

        async with async_playwright() as playwright:
            browser, context, _, _ = await create_context_with_policy(
                playwright,
                platform="instagram",
                account_id=account_id,
                headless=headless,
                storage_state=resolve_cookie_file(account_file),
                force_ephemeral=True,
                disable_proxy=disable_proxy,
                ignore_policy_proxy=bool(proxy),
                enable_fingerprint_init_script=False,
                enable_stealth_init_script=False,
                base_context_opts={
                    "locale": "en-US", "viewport": {"width": 1440, "height": 900},
                    "ignore_https_errors": False,
                },
                launch_kwargs={"proxy": proxy} if proxy else None,
            )
            try:
                if instagram_session_user_id(await context.cookies(INSTAGRAM_HOME_URL)) != str(user_id):
                    raise RuntimeError("Instagram 登录已失效或账号不一致，请重新登录后重试")
                page = await context.new_page()
                return await _publish_from_page(
                    page, context, str(user_id), paths, _caption(title, description, tags),
                    content_type=content_type, task_id=kwargs.get("task_id"),
                    task_data=kwargs.get("task_data"), account=kwargs.get("account"),
                )
            finally:
                with suppress(Exception):
                    await context.close()
                if browser is not None:
                    with suppress(Exception):
                        await browser.close()


instagram_upload = InstagramUpload()
