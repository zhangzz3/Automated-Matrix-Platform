"""Read music metadata through the logged-in Creator Center music picker."""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
import logging
import re
from urllib.parse import parse_qs, urlparse

MUSIC_PAGE_URL = (
    "https://creator.douyin.com/creator-micro/content/post/image"
    "?default-tab=3&enter_from=publish_page&media_type=image&type=new"
)
MUSIC_SOURCE_LABELS = {"recommend": "推荐", "rank": "热门榜", "fav": "收藏"}
MUSIC_RESPONSE_TIMEOUT_SECONDS = 15
MUSIC_REQUEST_TIMEOUT_SECONDS = 5
MUSIC_RENDER_TIMEOUT_SECONDS = 8
logger = logging.getLogger(__name__)


@asynccontextmanager
async def _music_responses(page, requested=None):
    captured: list[dict] = []
    pending: set[asyncio.Task] = set()

    def on_request(request):
        parsed = urlparse(request.url)
        if (requested is None or parsed.hostname != "creator.douyin.com"
                or parsed.path != "/web/api/media/music/list"):
            return
        query = parse_qs(parsed.query)
        requested.append({
            "type": (query.get("type") or [""])[0],
            "category_id": (query.get("category_id") or [""])[0],
            "cursor": (query.get("cursor") or ["0"])[0],
        })

    async def capture(response):
        parsed = urlparse(response.url)
        if parsed.hostname != "creator.douyin.com" or parsed.path != "/web/api/media/music/list":
            return
        query = parse_qs(parsed.query)
        try:
            body = await response.json()
        except Exception:
            body = None
        captured.append({
            "type": (query.get("type") or [""])[0],
            "category_id": (query.get("category_id") or [""])[0],
            "cursor": (query.get("cursor") or ["0"])[0],
            "status": response.status,
            "body": body,
        })

    def on_response(response):
        task = asyncio.create_task(capture(response))
        pending.add(task)
        task.add_done_callback(pending.discard)

    # Subscribe before navigation/opening: the default recommended response can
    # arrive while the music drawer is still rendering its tabs.
    page.on("response", on_response)
    page.on("request", on_request)
    try:
        yield captured
    finally:
        page.remove_listener("response", on_response)
        page.remove_listener("request", on_request)
        for task in tuple(pending):
            task.cancel()
        if pending:
            await asyncio.gather(*tuple(pending), return_exceptions=True)


async def open_music_picker(page):
    """Click the actual action, never the identically named section heading."""
    trigger = page.locator('[class*="container-right-"] [class*="action-"]').filter(
        has_text=re.compile(r"^(选择|修改)音乐$"),
    ).first
    try:
        await trigger.wait_for(state="visible", timeout=25000)
        await trigger.click(timeout=5000)
        await page.locator('[role="tab"][data-scrollkey^="recommend-"]').first.wait_for(
            state="visible", timeout=10000,
        )
    except Exception as exc:
        path = urlparse(page.url).path.lower()
        if "login" in path or "passport" in path:
            raise RuntimeError("抖音登录态已失效，请先重新登录该账号") from exc
        raise RuntimeError("抖音选曲窗口未就绪，请稍后重试或打开创作中心检查页面") from exc


async def _select_source(page, source, category_id=""):
    label = MUSIC_SOURCE_LABELS[source]
    if category_id:
        if not re.fullmatch(r"[\w-]{1,100}", category_id):
            raise ValueError("音乐榜单分类无效，请重新选择音乐")
        tab = page.locator(f'[role="tab"][data-scrollkey="{source}-{category_id}-bar"]').first
    else:
        tab = page.locator(f'[role="tab"][data-scrollkey^="{source}-"]').first
    try:
        await tab.wait_for(state="visible", timeout=10000)
        key = await tab.get_attribute("data-scrollkey") or ""
        category_id = key.removeprefix(f"{source}-").removesuffix("-bar")
        if await tab.get_attribute("aria-selected") != "true":
            await tab.click(timeout=5000)
        return category_id
    except Exception as exc:
        raise RuntimeError(f"抖音选曲窗口的“{label}”分类未就绪，请稍后重试") from exc


async def _wait_music_response(page, captured, source, category_id, cursor="0", start=0):
    deadline = asyncio.get_running_loop().time() + MUSIC_RESPONSE_TIMEOUT_SECONDS
    while asyncio.get_running_loop().time() < deadline:
        match = next((entry for entry in reversed(captured[start:])
                      if entry["type"] == source and entry["category_id"] == category_id
                      and (entry["cursor"] or "0") == cursor), None)
        if match is not None:
            return match
        await page.wait_for_timeout(100)
    raise RuntimeError(
        f"抖音“{MUSIC_SOURCE_LABELS[source]}”音乐接口响应超时（分页 {cursor}），已停止选曲"
    )


def _has_music_request(requested, source, category_id, cursor):
    return any(entry["type"] == source and entry["category_id"] == category_id
               and (entry["cursor"] or "0") == cursor for entry in requested)


async def _request_next_music_page(page, requested, source, category_id, cursor):
    # A matching prefetch is already in flight; do not scroll past it or discard
    # its response. Each cursor is consumed once by select_music_from_source.
    if _has_music_request(requested, source, category_id, cursor):
        return
    scroller = page.locator('[class*="music-collection-container-"]').first
    await scroller.evaluate("el => { el.scrollTop = el.scrollHeight; }")
    deadline = asyncio.get_running_loop().time() + MUSIC_REQUEST_TIMEOUT_SECONDS
    while asyncio.get_running_loop().time() < deadline:
        if _has_music_request(requested, source, category_id, cursor):
            logger.info("[DouyinMusic] next_request source=%s category=%r cursor=%r",
                        source, category_id, cursor)
            return
        await page.wait_for_timeout(100)
    raise RuntimeError(
        f"未触发下一页音乐请求（{MUSIC_SOURCE_LABELS[source]}，分页 {cursor}），已停止选曲"
    )


def _response_songs(entry, source):
    body = entry["body"]
    label = MUSIC_SOURCE_LABELS[source]
    if (entry["status"] >= 400 or not isinstance(body, dict)
            or body.get("status_code") not in (0, "0")):
        raise RuntimeError(f"抖音“{label}”音乐接口返回异常，请打开创作中心检查登录状态")
    songs = body.get("songs")
    if songs is None:
        songs = []
    if not isinstance(songs, list):
        raise RuntimeError(f"抖音“{label}”音乐数据格式异常，请稍后重试")
    return [song for song in songs if isinstance(song, dict) and song.get("music_id")]


async def read_music_list(page, source: str, limit: int = 20) -> dict:
    """Read only metadata from the current account's real music drawer."""
    if source not in {*MUSIC_SOURCE_LABELS, "all"}:
        raise ValueError("不支持的音乐分类")
    async with _music_responses(page) as captured:
        await page.goto(MUSIC_PAGE_URL, wait_until="domcontentloaded", timeout=45000)
        await open_music_picker(page)
        items = []
        sources = list(MUSIC_SOURCE_LABELS) if source == "all" else [source]
        for item_source in sources:
            category_id = await _select_source(page, item_source)
            match = await _wait_music_response(page, captured, item_source, category_id)
            songs = _response_songs(match, item_source)
            seen = set()
            for song in songs[:limit]:
                if not isinstance(song, dict) or not song.get("music_id"):
                    continue
                music_id = str(song["music_id"])
                if music_id in seen:
                    continue
                seen.add(music_id)
                items.append({
                    "music_id": music_id,
                    "music_name": str(song.get("music_name") or ""),
                    "music_author": str(song.get("music_author") or ""),
                    "duration": int(song.get("duration") or 0),
                    "play_url": str(song.get("play_url") or ""),
                    "user_count": int(song.get("user_count") or 0),
                    "source": item_source,
                    "category_id": category_id,
                })
        return {"items": items, "total": len(items), "source": source}


def _normalize_text(value):
    return " ".join(re.sub(r"[\u200b-\u200d\ufeff]", "", str(value or "")).split())


def _song_identity(song):
    duration = max(0, int(song.get("duration") or 0))
    return (_normalize_text(song.get("music_name")), _normalize_text(song.get("music_author")),
            f"{duration // 60:02d}:{duration % 60:02d}")


async def _music_row_identities(page):
    metadata = await page.locator(
        '[class*="music-collection-container-"] [class*="card-wrapper-"]'
    ).evaluate_all("""els => els.map(e => ({
        name: e.querySelector('[class*="song-name-"]')?.textContent || '',
        author: e.querySelector('.song-author')?.textContent || '',
        duration: e.querySelector('.song-duration')?.textContent || ''
    }))""")
    return [(_normalize_text(row["name"]), _normalize_text(row["author"]),
             _normalize_text(row["duration"])) for row in metadata]


async def _wait_music_page_rendered(page, songs, source, cursor):
    """A response is not proof that React has appended its rows yet."""
    expected = Counter(_song_identity(song) for song in songs)
    deadline = asyncio.get_running_loop().time() + MUSIC_RENDER_TIMEOUT_SECONDS
    while asyncio.get_running_loop().time() < deadline:
        rendered = Counter(await _music_row_identities(page))
        if expected <= rendered:
            return
        await page.wait_for_timeout(100)
    raise RuntimeError(
        f"抖音“{MUSIC_SOURCE_LABELS[source]}”音乐接口已返回，"
        f"但列表未渲染完成（分页 {cursor}），已停止选曲"
    )


async def verify_music_on_form(page, music):
    """Check again immediately before publishing after other form edits."""
    identity = _song_identity(music)
    selected_name = page.locator('[class*="sub-desc-title-"]').first
    await selected_name.wait_for(state="visible", timeout=8000)
    selected_duration = page.locator('[class*="sub-desc-duration-"]').first
    action = page.locator('[class*="container-right-"] [class*="action-"]').filter(has_text="修改音乐").first
    actual_name = _normalize_text(await selected_name.text_content())
    actual_duration = _normalize_text(await selected_duration.text_content())
    modify_visible = await action.is_visible()
    mismatches = []
    if actual_name != identity[0]:
        mismatches.append("音乐名称不符")
    if actual_duration != identity[2]:
        mismatches.append(f"页面时长 {actual_duration or '未显示'}，预期 {identity[2]}")
    if not modify_visible:
        mismatches.append("未显示修改音乐按钮")
    if mismatches:
        logger.error("[DouyinMusic] mounted_form_mismatch name_matches=%s duration=%r expected=%r modify_visible=%s",
                     actual_name == identity[0], actual_duration, identity[2], modify_visible)
        raise RuntimeError(
            f"抖音发布页未确认挂载所选音乐（{'；'.join(mismatches)}），已停止发布，请重新选择"
        )


async def _apply_song(page, target, loaded_songs):
    """Bind an API ID to a unique DOM row before clicking its Use button.

    Current Douyin rows do not expose music_id in their DOM. Never pretend a
    name match is an ID match: require unique name+author+duration in both the
    current API response and DOM, and refuse indistinguishable different IDs.
    """
    identity = _song_identity(target)
    equivalent_ids = {str(song["music_id"]) for song in loaded_songs
                      if _song_identity(song) == identity}
    if len(equivalent_ids) != 1:
        raise RuntimeError("榜单中有无法区分的同名音乐，已停止选曲，请重新选择")
    rows = page.locator('[class*="music-collection-container-"] [class*="card-wrapper-"]')
    deadline = asyncio.get_running_loop().time() + MUSIC_RENDER_TIMEOUT_SECONDS
    indexes = []
    while asyncio.get_running_loop().time() < deadline:
        identities = await _music_row_identities(page)
        indexes = [i for i, row_identity in enumerate(identities) if row_identity == identity]
        if indexes:
            break
        await page.wait_for_timeout(100)
    if not indexes:
        raise RuntimeError("音乐接口已找到所选ID，但对应页面条目未渲染完成，已停止选曲")
    if len(indexes) != 1:
        raise RuntimeError("无法唯一定位所选音乐的页面条目，已停止选曲，请重新选择")
    row = rows.nth(indexes[0])
    await row.scroll_into_view_if_needed(timeout=5000)
    await row.hover(timeout=5000)
    current_identity = (
        _normalize_text(await row.locator('[class*="song-name-"]').text_content()),
        _normalize_text(await row.locator('.song-author').text_content()),
        _normalize_text(await row.locator('.song-duration').text_content()),
    )
    if current_identity != identity:
        raise RuntimeError("音乐列表在选曲时发生变化，已停止发布，请重新选择")
    await row.locator('button[class*="apply-btn-"]').click(timeout=5000)

    # A click alone is not success: the drawer must close and the published
    # form must display the chosen name/duration and the Modify Music action.
    await page.locator('[role="tab"][data-scrollkey^="recommend-"]').first.wait_for(
        state="hidden", timeout=8000,
    )
    await verify_music_on_form(page, target)
    return {"music_id": str(target["music_id"]), "music_name": target["music_name"],
            "music_author": target.get("music_author") or "", "duration": int(target.get("duration") or 0),
            "verified": True, "verification": "source_id_unique_row_and_form"}


async def select_music_from_source(page, music: dict, *, max_pages=6) -> dict:
    """Find an exact ID in its saved source; never search or silently replace it."""
    music_id = str(music.get("music_id") or "").strip()
    source = str(music.get("source") or "").strip()
    if not music_id or source not in MUSIC_SOURCE_LABELS:
        raise RuntimeError("所选音乐缺少音乐ID或来源榜单，请在客户端重新选择音乐")
    requested = []
    async with _music_responses(page, requested) as captured:
        await open_music_picker(page)
        category_id = await _select_source(page, source, str(music.get("category_id") or ""))
        cursor = "0"
        seen_cursors = set()
        loaded_songs = []
        for page_index in range(max_pages):
            # Match every response by exact source/category/cursor, including
            # responses prefetched while the previous page was rendering.
            entry = await _wait_music_response(page, captured, source, category_id, cursor)
            songs = _response_songs(entry, source)
            loaded_songs.extend(songs)
            target = next((song for song in songs if str(song["music_id"]) == music_id), None)
            logger.info(
                "[DouyinMusic] page_response source=%s category=%r page=%s cursor=%r "
                "http=%s songs=%s target_found=%s",
                source, category_id, page_index + 1, cursor, entry["status"], len(songs), target is not None,
            )
            if target is not None:
                evidence = await _apply_song(page, target, loaded_songs)
                return {**evidence, "source": source, "category_id": category_id}
            body = entry["body"]
            next_cursor = str(body.get("cursor") or "")
            if (page_index + 1 >= max_pages or not body.get("has_more") or not next_cursor
                    or next_cursor == cursor or next_cursor in seen_cursors):
                break
            seen_cursors.add(cursor)
            await _wait_music_page_rendered(page, songs, source, cursor)
            await _request_next_music_page(page, requested, source, category_id, next_cursor)
            cursor = next_cursor
        raise RuntimeError(
            f"在“{MUSIC_SOURCE_LABELS[source]}”榜单的限定范围内未找到所选音乐，"
            "推荐可能已更新，请在客户端重新选择；本次未继续发布"
        )
