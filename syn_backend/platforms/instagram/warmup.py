"""Instagram browsing and interactions through the signed-in desktop UI."""

import asyncio
from contextlib import suppress
import json
import re
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

from app_new.platforms.instagram import INSTAGRAM_HOME_URL, inspect_instagram_session, instagram_session_user_id
from utils.playwright_provider import TimeoutError as PlaywrightTimeout


_SEARCH = 'input[aria-label="搜索输入"], input[aria-label="搜尋輸入"], input[aria-label="Search input"], input[placeholder="Search"], input[placeholder="搜索"]'
_MEDIA_PATH = re.compile(r"/(?:[A-Za-z0-9_.]{1,30}/)?(?:p|reels?)/[A-Za-z0-9_-]+/?")
_PROFILE_PATH = re.compile(r"/[A-Za-z0-9_.]{1,30}/?")
_TAG_PATH = re.compile(r"/explore/tags/([^/]+)/?")
_VIDEO_LINK = 'main a[href*="/p/"], main a[href*="/reel/"], main a[href*="/reels/"]'
_VIDEO_MARKER = 'video, svg[aria-label="Reels" i], svg[aria-label="Video" i], svg[aria-label="视频"], svg[aria-label="影片"]'
_ACTIONS = {
    "like": (r"Like|赞|讚", r"Unlike|取消赞|取消讚|收回讚"),
    "favorite": (r"Save|收藏|儲存", r"Remove from saved|Unsave|取消收藏|移除收藏|取消儲存"),
    "follow": (r"Follow|关注|追蹤", r"Following|Requested|已关注|已请求|追蹤中|已提出請求"),
}


async def check_session(page, user_id):
    url = urlsplit(page.url)
    if url.scheme != "https" or url.hostname not in {"www.instagram.com", "instagram.com"}:
        raise RuntimeError("Instagram 页面已跳转到站外")
    status, _ = await inspect_instagram_session(page, page.context)
    if status == "verification":
        raise RuntimeError("Instagram 要求人工安全验证，请在账号管理中完成后重试")
    if status == "login_required":
        raise RuntimeError("Instagram 登录已失效，请重新登录")
    if instagram_session_user_id(await page.context.cookies(INSTAGRAM_HOME_URL)) != user_id:
        raise RuntimeError("Instagram 登录账号与任务账号不一致")


async def navigate(page, url):
    await page.goto(url, wait_until="commit", timeout=20000)


async def dismiss_notifications(page):
    prompt = page.get_by_role("dialog").filter(has=page.get_by_text(
        re.compile(r"^(打开通知|开启通知|開啟通知|Turn on Notifications)$", re.I)
    ))
    button = prompt.get_by_role("button", name=re.compile(r"^(以后再说|稍後再說|Not now)$", re.I))
    if await button.is_visible():
        await button.click(timeout=4000)


def hashtag_query(keyword):
    label = (keyword or "").strip().lstrip("#＃").strip()
    return f"#{label}" if label else ""


def _instagram_url(href):
    url = urlsplit(urljoin(INSTAGRAM_HOME_URL, href))
    if url.scheme == "https" and url.hostname in {"instagram.com", "www.instagram.com"}:
        return url
    return None


def _is_hashtag_collection(href, tag):
    url = _instagram_url(href)
    if url is None:
        return False
    match = _TAG_PATH.fullmatch(unquote(url.path))
    if match:
        return match[1].casefold() == tag.casefold()
    return url.path.rstrip("/") == "/explore/search/keyword" and any(
        value.casefold() == f"#{tag}".casefold() for value in parse_qs(url.query).get("q", [])
    )


async def open_hashtag_collection(page, query, user_id):
    await navigate(page, urljoin(INSTAGRAM_HOME_URL, "/explore/"))
    await check_session(page, user_id)
    await dismiss_notifications(page)
    field = page.locator(_SEARCH).filter(visible=True).first
    if not await field.is_visible():
        search_icon = page.locator(
            'svg[aria-label="搜索"], svg[aria-label="搜尋"], svg[aria-label="Search"]'
        ).filter(visible=True).first
        await search_icon.wait_for(timeout=12000)
        await dismiss_notifications(page)
        await search_icon.click(timeout=6500)
    await field.fill(query, timeout=6500)
    tag = query[1:]
    prefixes = {f"/explore/tags/{tag}", f"/explore/tags/{quote(tag, safe='')}"}
    first = page.locator(", ".join(
        f'a[href*={json.dumps(prefix, ensure_ascii=False)} i]' for prefix in prefixes
    )).filter(visible=True).first
    href = await first.get_attribute("href", timeout=8000)
    url = _instagram_url(href or "")
    match = _TAG_PATH.fullmatch(unquote(url.path)) if url else None
    if match is None:
        return ""
    await first.click(timeout=6500)
    await page.wait_for_url(lambda target: _is_hashtag_collection(target, match[1]), timeout=8000)
    await check_session(page, user_id)
    return page.url


def _collection_videos(page):
    cards = page.locator(_VIDEO_LINK)
    return cards.filter(has=page.locator(_VIDEO_MARKER)).or_(
        cards.and_(page.locator('a[href*="/reel/"], a[href*="/reels/"]'))
    ).filter(visible=True)


async def collection_video_links(page):
    cards = _collection_videos(page)
    await cards.first.wait_for(timeout=8000)
    hrefs = await cards.evaluate_all("links => links.map(link => link.getAttribute('href'))")
    links = {}
    for href in hrefs:
        url = _instagram_url(href)
        if url and _MEDIA_PATH.fullmatch(url.path):
            links.setdefault(url.path.rstrip("/").split("/")[-1], href)
    return links


async def open_collection_video(page, href):
    card = _collection_videos(page).and_(page.locator(f'a[href={json.dumps(href, ensure_ascii=False)}]')).first
    await card.click(timeout=6500)
    await page.get_by_role("dialog").locator("video").filter(visible=True).first.wait_for(timeout=8000)


async def return_to_collection(page, collection_url):
    dialog = page.get_by_role("dialog").filter(visible=True)
    if await dialog.count() == 1:
        await page.keyboard.press("Escape")
        with suppress(PlaywrightTimeout):
            await dialog.wait_for(state="hidden", timeout=3000)
    if page.url != collection_url or await dialog.count():
        await navigate(page, collection_url)


async def _playing_video(surface):
    videos = surface.locator("video").filter(visible=True)
    for index in range(await videos.count()):
        item = videos.nth(index)
        in_view = await item.evaluate("""v => {
            const rect = v.getBoundingClientRect()
            return rect.height > 0 && rect.bottom > innerHeight * .42 && rect.top < innerHeight * .58
        }""")
        if in_view:
            return item
    return None


async def visible_media(page, *, in_collection=False):
    """Return the active item's id, media surface, and its own action area."""
    if in_collection:
        dialog = page.get_by_role("dialog").filter(has=page.locator("video").filter(visible=True), visible=True)
        if await dialog.count() != 1 or await dialog.locator("video").filter(visible=True).count() != 1:
            return "", None, None
        video = await _playing_video(dialog)
        if video is None:
            return "", None, None
        source = await video.evaluate("v => v.currentSrc || v.src || ''")
        path = urlsplit(page.url).path
        return source or (path if _MEDIA_PATH.fullmatch(path) else ""), video, dialog

    video = await _playing_video(page)
    path = urlsplit(page.url).path
    if video:
        source = await video.evaluate("v => v.currentSrc || v.src || ''")
        scope = video.locator(
            """xpath=ancestor::*[.//*[local-name()='svg' and (@aria-label='Comment' or @aria-label='评论' or @aria-label='留言')]][1]"""
        )
        if await scope.locator("video").count() != 1:
            scope = None
        return source or (path if _MEDIA_PATH.fullmatch(path) else ""), video, scope
    if _MEDIA_PATH.fullmatch(path):
        article = page.locator("article").filter(visible=True)
        if await article.count() == 1 and await article.locator("img").count():
            return path, None, article
    return "", None, None


async def watch_media(page, signature, seconds, stopped, *, in_collection=False):
    elapsed = 0.0
    for _ in range(seconds):
        if stopped():
            break
        current, video, _ = await visible_media(page, in_collection=in_collection)
        if current != signature:
            break
        if video is None:
            await asyncio.sleep(1)
            elapsed += 1
            continue
        before = await video.evaluate("v => v.currentTime")
        await asyncio.sleep(1)
        with suppress(Exception):
            after = await video.evaluate("v => ({time: v.currentTime, playing: !v.paused && v.readyState >= 2})")
            if after["playing"] and abs(after["time"] - before) > 0.1:
                elapsed += 1
    return elapsed


async def _action_control(scope, labels):
    pattern = re.compile(f"^(?:{labels})$", re.I)
    icon_button = scope.get_by_role("img", name=pattern).locator(
        "xpath=ancestor::*[self::button or @role='button'][1]"
    ).filter(visible=True)
    if await icon_button.count():
        return icon_button
    return scope.get_by_role("button", name=pattern).filter(visible=True)


def collection_action_bar(scope):
    return scope.locator(
        'section:has(svg[aria-label="Comment" i], svg[aria-label="评论"], svg[aria-label="留言"])'
    ).filter(visible=True)


async def _author_profile_path(target):
    links = await target.locator("xpath=ancestor::header[1]").locator("a[href]").evaluate_all(
        "anchors => anchors.map(anchor => anchor.href)"
    )
    authors = set()
    for href in links:
        url = _instagram_url(href)
        if url and _PROFILE_PATH.fullmatch(url.path):
            authors.add(url.path.rstrip("/").lower())
    return authors.pop() if len(authors) == 1 else ""


async def _verify_follow_on_profile(context, author_path, active):
    profile = None
    try:
        profile = await context.new_page()
        await profile.goto(urljoin(INSTAGRAM_HOME_URL, author_path + "/"), wait_until="commit", timeout=8000)
        url = _instagram_url(profile.url)
        if not url or url.path.rstrip("/").lower() != author_path:
            return False
        state = profile.locator("main header").get_by_text(
            re.compile(f"^(?:{active})$", re.I)
        ).locator("xpath=ancestor-or-self::*[self::button or @role='button'][1]").filter(visible=True)
        await state.first.wait_for(timeout=6000)
        url = _instagram_url(profile.url)
        return bool(url and url.path.rstrip("/").lower() == author_path and await state.count() == 1)
    except Exception:
        # A failed readback cannot confirm the earlier click.
        return False
    finally:
        if profile is not None:
            with suppress(Exception):
                await profile.close()


async def toggle_action(scope, action, *, in_collection=False):
    idle, active = _ACTIONS[action]
    if in_collection and action in {"like", "favorite"}:
        scope = collection_action_bar(scope)
        if await scope.count() != 1:
            return False
        if action == "favorite":
            active += "|Remove|移除"
    if await (await _action_control(scope, active)).count():
        return False
    target = await _action_control(scope, idle)
    if await target.count() != 1:
        return False
    author_path = await _author_profile_path(target) if action == "follow" and in_collection else ""
    try:
        await target.click(timeout=4000)
    except PlaywrightTimeout:
        return False
    try:
        await (await _action_control(scope, active)).first.wait_for(timeout=5000)
        return True
    except PlaywrightTimeout:
        if author_path and not await target.is_visible():
            return await _verify_follow_on_profile(scope.page.context, author_path, active)
    return False


async def open_comments(scope, editor_scope=None):
    editor_scope = scope if editor_scope is None else editor_scope
    field = editor_scope.get_by_role("textbox", name=re.compile(r"Add a comment|添加评论|發表留言|新增留言", re.I)).or_(
        editor_scope.locator('textarea[placeholder*="comment" i], textarea[placeholder*="评论"], textarea[placeholder*="留言"]')
    ).filter(visible=True)
    try:
        if not await field.count():
            await (await _action_control(scope, "Comment|评论|留言")).click(timeout=4500)
        await field.first.wait_for(timeout=5000)
    except PlaywrightTimeout:
        return None
    return field if await field.count() == 1 else None


async def browse_comments(scope, editor_scope=None):
    field = await open_comments(scope, editor_scope)
    if field is None:
        return False
    await field.evaluate("""node => {
        for (let pane = node.parentElement; pane && pane !== document.body; pane = pane.parentElement) {
            const scrollable = [...pane.querySelectorAll('ul, [role=list], div')].find(el =>
                el.clientHeight > 80 && el.scrollHeight > el.clientHeight
                    && /auto|scroll/.test(getComputedStyle(el).overflowY)
            )
            if (scrollable) {
                scrollable.scrollBy(0, Math.min(320, scrollable.clientHeight))
                break
            }
        }
    }""")
    await asyncio.sleep(1)
    return True


async def comment_on_media(page, scope, text, signature, *, in_collection=False):
    editor_scope = scope if in_collection else page
    field = await open_comments(scope, editor_scope)
    if field is None or (await visible_media(page, in_collection=in_collection))[0] != signature:
        return False
    posted = editor_scope.get_by_text(text, exact=True).and_(
        editor_scope.locator(":not(form, form *, [contenteditable], [contenteditable] *)")
    ).filter(visible=True)
    if await posted.count():
        return False
    form = field.locator("xpath=ancestor::form[1]")
    send = form.get_by_role("button", name=re.compile(r"^(Post|Publish|发帖|发布|发表|發佈|發表)$", re.I))
    if await send.count() != 1:
        return False
    try:
        await field.fill(text, timeout=5000)
        if (await visible_media(page, in_collection=in_collection))[0] != signature:
            return False
        await send.click(timeout=5000)
        await posted.first.wait_for(timeout=12000)
        return (await visible_media(page, in_collection=in_collection))[0] == signature
    except PlaywrightTimeout:
        return False


async def advance_reel(page, signature):
    await page.keyboard.press("Escape")
    await page.keyboard.press("ArrowDown")
    for _ in range(4):
        await asyncio.sleep(.5)
        current, _, _ = await visible_media(page)
        if current and current != signature:
            return True
    await page.mouse.wheel(0, 750)
    for _ in range(4):
        await asyncio.sleep(.5)
        current, _, _ = await visible_media(page)
        if current and current != signature:
            return True
    return False
