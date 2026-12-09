"""Read the signed-in account's Instagram profile and Reels analytics."""

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import datetime
import re
from urllib.parse import urlsplit

from app_new.platforms.instagram import (
    INSTAGRAM_HOME_URL,
    instagram_session_user_id,
    read_instagram_viewer_profile,
)
from fastapi_app.core.timezone_utils import BEIJING_TZ
from myUtils.account_network import resolve_account_network
from myUtils.playwright_context_factory import create_context_with_policy
from platforms.path_utils import resolve_cookie_file
from utils.playwright_provider import async_playwright


_TIMELINE = "xdt_api__v1__feed__user_timeline_graphql_connection"
_MAX_PAGES = 10
_BACKFILL_PAGES = 3


async def profile_handle(account, context, user_id):
    for name in (account.get("original_name"), account.get("name")):
        if isinstance(name, str) and re.fullmatch(r"@[A-Za-z0-9_.]{1,30}", name):
            return name[1:]
    viewer = await read_instagram_viewer_profile(context, user_id)
    if not viewer or not viewer.username:
        raise ValueError("无法确认 Instagram 主页，请重新登录")
    return viewer.username


async def read_recent_posts(context, account, user_id):
    if instagram_session_user_id(await context.cookies(INSTAGRAM_HOME_URL)) != user_id:
        raise ValueError("Instagram 登录已失效或账号不一致")
    handle = await profile_handle(account, context, user_id)
    page = await context.new_page()
    try:
        items = {}
        received, _ = await _read_grid(page, handle, user_id, reel=False, items=items, page_limit=1)
        if not received:
            raise RuntimeError("没有读取到 Instagram 主页作品")
        return list(items.values())
    finally:
        with suppress(Exception):
            await page.close()


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _normalize_media(media: dict, user_id: str, *, reel: bool) -> dict | None:
    owner = media.get("user") or {}
    code = media.get("code")
    if str(owner.get("pk") or owner.get("id") or media.get("owner_id") or "") != user_id:
        return None
    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", code):
        return None

    is_reel = reel or media.get("product_type") == "clips"
    publish_date = None
    if type(media.get("taken_at")) is int and media["taken_at"] > 0:
        with suppress(ValueError, OverflowError, OSError):
            publish_date = datetime.fromtimestamp(media["taken_at"], BEIJING_TZ).isoformat()
    choices = (media.get("image_versions2") or {}).get("candidates") or []
    thumbnail = choices[0].get("url") if choices else media.get("display_uri")
    play_count = _count(media.get("play_count"))
    return {
        "video_id": code,
        "video_url": f"{INSTAGRAM_HOME_URL}{'reel' if is_reel else 'p'}/{code}/",
        "title": (media.get("caption") or {}).get("text") or media.get("title") or None,
        "thumbnail": thumbnail if isinstance(thumbnail, str) and thumbnail.startswith("https://") else None,
        "publish_date": publish_date,
        "play_count": play_count if play_count is not None else _count(media.get("view_count")),
        "like_count": _count(media.get("like_count")),
        "comment_count": _count(media.get("comment_count")),
        "share_count": _count(media.get("reshare_count")),
        "collect_count": None,
        "raw_data": {
            "media_type": "reel" if is_reel else "post",
            "media_count": _count(media.get("carousel_media_count")) or (
                len(media.get("carousel_media") or []) or 1
            ),
        },
    }


async def _read_grid(page, handle: str, user_id: str, *, reel: bool, items: dict, page_limit=_MAX_PAGES,
                     progress=None) -> tuple[bool, bool]:
    """Follow pagination driven by the profile UI and merge metrics by shortcode."""
    queue = asyncio.Queue()
    path = f"/{handle}/" + ("reels/" if reel else "")

    async def receive(response):
        url = urlsplit(response.url)
        if (url.scheme, url.hostname, url.path.rstrip("/")) != ("https", "www.instagram.com", "/api/graphql"):
            return
        if response.status != 200 or response.request.method != "POST":
            return
        try:
            data = (await response.json()).get("data") or {}
            if reel:
                owner = data.get("fetch__XDTUserDict") or {}
                connection = owner.get("clips_connection") if str(owner.get("id")) == user_id else None
            else:
                connection = data.get(_TIMELINE)
            if isinstance(connection, dict) and isinstance(connection.get("edges"), list):
                queue.put_nowait(connection)
        except Exception:
            # Unrelated requests can be cancelled when switching profile tabs.
            return

    page.on("response", receive)
    try:
        await page.goto(INSTAGRAM_HOME_URL.rstrip("/") + path, wait_until="commit", timeout=22000)
        received = False
        resume_after = progress.get("last_code") if progress is not None else None
        pages_added = 0
        for index in range(page_limit):
            try:
                connection = await asyncio.wait_for(queue.get(), timeout=18 if index == 0 else 6)
            except asyncio.TimeoutError:
                return received, False
            if urlsplit(page.url).path.rstrip("/").lower() != path.rstrip("/").lower():
                return received, False
            received = True
            page_items = []
            for edge in connection["edges"]:
                node = (edge or {}).get("node") or {}
                media = _normalize_media(node.get("media") or node, user_id, reel=reel)
                if media:
                    page_items.append(media)
            codes = [media["video_id"] for media in page_items]
            if resume_after in codes:
                page_items = page_items[codes.index(resume_after) + 1:]
                resume_after = None
            if not resume_after:
                for media in page_items:
                    entry = items.setdefault(media["video_id"], {})
                    entry.update({key: value for key, value in media.items() if value is not None})
                if progress is not None and page_items:
                    progress["last_code"] = page_items[-1]["video_id"]
                    pages_added += 1
            if not (connection.get("page_info") or {}).get("has_next_page"):
                if progress is not None:
                    if resume_after:
                        # The checkpoint was removed on Instagram. Start a fresh scan next time.
                        progress.clear()
                        return True, False
                    progress["done"] = True
                return True, True
            if index == page_limit - 1 or (progress is not None and pages_added >= _BACKFILL_PAGES):
                break
            if codes:
                with suppress(Exception):
                    await page.locator(f'a[href*="/{codes[-1]}/"]').last.scroll_into_view_if_needed(timeout=2500)
            await page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
        return received, False
    finally:
        page.remove_listener("response", receive)


@asynccontextmanager
async def instagram_account_context(account: dict):
    user_id = str(account.get("user_id") or "")
    if not user_id:
        raise ValueError("Instagram 账号缺少平台 ID，请重新登录")
    network = resolve_account_network(account["account_id"], platform="instagram")
    proxy = network.get("proxy")
    async with async_playwright() as playwright:
        browser, context, _, _ = await create_context_with_policy(
            playwright,
            platform="instagram",
            account_id=account["account_id"],
            headless=True,
            storage_state=resolve_cookie_file(account["cookie_file"]),
            force_ephemeral=True,
            disable_proxy=network["disable_proxy"],
            ignore_policy_proxy=bool(proxy),
            enable_fingerprint_init_script=False,
            enable_stealth_init_script=False,
            base_context_opts={"viewport": {"width": 1440, "height": 900}, "ignore_https_errors": False},
            launch_kwargs={"proxy": proxy} if proxy else None,
        )
        try:
            if instagram_session_user_id(await context.cookies(INSTAGRAM_HOME_URL)) != user_id:
                raise ValueError("Instagram 登录已失效或账号不一致，请重新登录")
            yield context, user_id
        finally:
            with suppress(Exception):
                await context.close()
            if browser:
                with suppress(Exception):
                    await browser.close()


async def read_instagram_analytics(account: dict, *, backfill_progress=None) -> tuple[list[dict], bool]:
    async with instagram_account_context(account) as (context, user_id):
        handle = await profile_handle(account, context, user_id)
        items = {}
        async def read_tab(reel, key):
            progress = None if backfill_progress is None else backfill_progress.setdefault(key, {})
            if progress is not None and progress.get("done"):
                return True, True
            page = await context.new_page()
            try:
                return await _read_grid(
                    page, handle, user_id, reel=reel, items=items,
                    page_limit=60 if progress is not None else 1, progress=progress,
                )
            finally:
                with suppress(Exception):
                    await page.close()

        timeline, reels = await asyncio.gather(read_tab(False, "posts"), read_tab(True, "reels"), return_exceptions=True)
        valid = [tab for tab in (timeline, reels) if not isinstance(tab, BaseException) and tab[0]]
        if not valid:
            raise ValueError("Instagram 主页未返回作品列表，请确认账号登录和网络后刷新")
        complete = len(valid) == 2 and (backfill_progress is None or all(tab[1] for tab in valid))
        return list(items.values()), complete
