"""TikTok Studio photo-post music integration.

TikTok exposes three different music sources in the photo editor:

* ``recommend`` (For You / 推荐) is tied to the current photo upload and
  returns ``music_list`` from ``/aweme/v1/music/recommend/by/video/``.
* ``fav`` (Favorites / 收藏) is account-scoped and uses
  ``/api/user/collect/music_list/``.
* ``recent`` (Recent / 最近使用) is account-scoped and uses
  ``/aweme/v1/music/detail/list/`` after a song has been used once.

The helpers deliberately keep the browser as the source of truth.  The
recommendation request needs the upload-generated ``zip_uri`` and
``creation_id``; callers must prepare the photo editor before opening the
picker. Publishing requires an exact music ID from a response produced by the
picker, a unique rendered row, and confirmation in the editor's music card.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
import re
from typing import Any, Iterable
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse


TIKTOK_PHOTO_EDITOR_URL = "https://www.tiktok.com/tiktokstudio/upload/post/photo?lang=en"
MUSIC_SOURCE_LABELS = {
    "recommend": ("For You", "Recommended", "推荐"),
    "fav": ("Favorites", "收藏"),
    "recent": ("Recent", "Recently used", "最近使用"),
}
_SOURCE_DISPLAY_NAMES = {"recommend": "推荐", "fav": "收藏", "recent": "最近使用"}
MUSIC_RESPONSE_TIMEOUT_SECONDS = 20
MUSIC_RENDER_TIMEOUT_SECONDS = 20
PHOTO_EDITOR_TIMEOUT_SECONDS = 120
_MUSIC_SEARCH_INPUT = 'input[placeholder="搜索音乐"], input[placeholder*="Search music" i]'
_MUSIC_ROWS = '[class*="MusicPanelMusicItem__content"]:visible'
_MUSIC_REPLACE = re.compile(r"^(Replace|Change sound|替换|更换)$", re.I)
_MUSIC_USE = re.compile(r"^(Use|使用)$", re.I)
_MUSIC_ROW_DETAILS = """row => {
  const tagged = row.closest('[data-music-id], [data-sound-id]')
    || row.querySelector('[data-music-id], [data-sound-id]');
  return {
    title: row.querySelector('[class*="infoBasicTitle"]')?.innerText || '',
    desc: row.querySelector('[class*="infoBasicDesc"]')?.innerText || '',
    id: tagged?.getAttribute('data-music-id') || tagged?.getAttribute('data-sound-id') || ''
  };
}"""


def _first_url(value: Any) -> str:
    if isinstance(value, dict):
        values = value.get("url_list")
        if isinstance(values, list) and values:
            return str(values[0] or "").strip()
        return str(value.get("uri") or "").strip()
    if isinstance(value, list) and value:
        return str(value[0] or "").strip()
    return str(value or "").strip()


def _duration_seconds(item: dict[str, Any]) -> int:
    raw = item.get("duration")
    if raw is None:
        raw = item.get("shoot_duration")
    if raw is None:
        raw = item.get("video_duration")
        try:
            raw = float(raw or 0) / 1000 if float(raw or 0) > 1000 else float(raw or 0)
        except (TypeError, ValueError):
            raw = 0
    try:
        return max(0, int(round(float(raw or 0))))
    except (TypeError, ValueError):
        return 0


def normalize_music_item(item: Any, source: str) -> dict[str, Any] | None:
    """Normalize a TikTok song for the publish schema."""

    if not isinstance(item, dict):
        return None
    source_key = str(source or "").strip().lower()
    if source_key not in MUSIC_SOURCE_LABELS:
        return None
    if source_key == "fav" and isinstance(item.get("music"), dict):
        # Studio favorites wrap the song alongside artist and stats objects.
        item = item["music"]
    music_id = str(item.get("id_str") or item.get("id") or item.get("mid") or "").strip()
    music_name = str(item.get("title") or item.get("music_name") or item.get("name") or "").strip()
    music_author = str(
        item.get("author")
        or item.get("authorName")
        or item.get("owner_nickname")
        or item.get("owner_handle")
        or ""
    ).strip()
    if not music_id or not music_name:
        return None
    cover = (
        item.get("cover_medium")
        or item.get("coverMedium")
        or item.get("cover_large")
        or item.get("coverLarge")
        or item.get("cover_thumb")
        or item.get("coverThumb")
    )
    return {
        "music_id": music_id,
        "music_name": music_name,
        "music_author": music_author,
        "duration": _duration_seconds(item),
        "source": source_key,
        "play_url": _first_url(item.get("play_url") or item.get("playUrl")),
        "cover_url": _first_url(cover),
        "user_count": int(item.get("user_count") or 0) if str(item.get("user_count") or "").isdigit() else 0,
        "is_original_sound": bool(item.get("is_original_sound", item.get("original"))),
        "is_commerce_music": bool(item.get("is_commerce_music")),
        "is_pgc": bool(item.get("is_pgc")),
    }


def _response_items(body: Any) -> list[dict[str, Any]]:
    if not isinstance(body, dict):
        return []
    for key in ("music_list", "musicList", "items", "list"):
        value = body.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _has_more(body: dict[str, Any]) -> bool:
    value = body.get("has_more")
    if value is None:
        value = body.get("hasMore")
    return bool(value)


def _next_cursor(body: dict[str, Any]) -> str:
    value = body.get("cursor")
    return str(value or "").strip()


def _source_for_path(path: str) -> str | None:
    path = str(path or "").lower()
    if path.endswith("/aweme/v1/music/recommend/by/video/"):
        return "recommend"
    if path.endswith("/api/user/collect/music_list/"):
        return "fav"
    if path.endswith("/aweme/v1/music/detail/list/"):
        return "recent"
    return None


def _replace_cursor(url: str, cursor: str) -> str:
    parsed = urlparse(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    query["cursor"] = [str(cursor)]
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, urlencode(query, doseq=True), parsed.fragment))


def _request_cursor(url: str) -> str:
    return parse_qs(urlparse(url).query).get("cursor", ["0"])[0]


@asynccontextmanager
async def _music_network_capture(page):
    requests: list[dict[str, Any]] = []
    responses: list[dict[str, Any]] = []
    pending: set[asyncio.Task] = set()

    def on_request(request):
        source = _source_for_path(urlparse(request.url).path)
        if not source:
            return
        requests.append({"source": source, "url": request.url, "method": request.method})

    async def read_response(response):
        source = _source_for_path(urlparse(response.url).path)
        if not source:
            return
        try:
            body = await response.json()
        except Exception:
            body = None
        responses.append({
            "source": source,
            "url": response.url,
            "status": response.status,
            "body": body,
        })

    def on_response(response):
        task = asyncio.create_task(read_response(response))
        pending.add(task)
        task.add_done_callback(pending.discard)

    page.on("request", on_request)
    page.on("response", on_response)
    try:
        yield requests, responses
    finally:
        page.remove_listener("request", on_request)
        page.remove_listener("response", on_response)
        if pending:
            for task in tuple(pending):
                task.cancel()
            await asyncio.gather(*tuple(pending), return_exceptions=True)


async def _wait_response(
    responses: list[dict[str, Any]], source: str, start: int = 0, page=None,
    *, cursor: str | None = None, timeout_seconds: float | None = None,
) -> dict[str, Any] | None:
    timeout = MUSIC_RESPONSE_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    deadline = asyncio.get_running_loop().time() + timeout
    started = asyncio.get_running_loop().time()
    while asyncio.get_running_loop().time() < deadline:
        for entry in responses[start:]:
            if entry.get("source") == source and isinstance(entry.get("body"), dict):
                if cursor is None or _request_cursor(entry["url"]) == cursor:
                    return entry
        if page is not None and source == "recent" and asyncio.get_running_loop().time() - started > 3:
            try:
                body_text = await page.locator("body").inner_text(timeout=500)
                if "No results" in body_text or "暂无" in body_text or "没有" in body_text:
                    return None
            except Exception:
                pass
        await page_sleep(responses, 0.1)
    return None


async def page_sleep(_value: Any, seconds: float) -> None:
    # Kept as a tiny indirection so tests can replace the wait without a
    # Playwright page dependency.
    await asyncio.sleep(seconds)


async def _click_exact(page, labels: Iterable[str]) -> bool:
    pattern = re.compile(r"^(?:" + "|".join(re.escape(label) for label in labels) + r")$", re.I)
    candidates = [
        page.get_by_role("tab", name=pattern),
        page.get_by_role("button", name=pattern),
        page.get_by_text(pattern, exact=True),
        page.locator("button").filter(has_text=pattern),
    ]
    for candidate in candidates:
        for index in range(await candidate.count()):
            try:
                item = candidate.nth(index)
                if await item.is_visible(timeout=400):
                    await item.click(force=True)
                    return True
            except Exception:
                continue
    return False


async def open_music_picker(page) -> None:
    if await page.locator(_MUSIC_SEARCH_INPUT).first.is_visible():
        return
    existing_tabs = page.get_by_role("tab", name=re.compile(r"^(For You|Favorites|Recent|推荐|收藏|最近使用)$", re.I))
    for index in range(await existing_tabs.count()):
        try:
            if await existing_tabs.nth(index).is_visible(timeout=300):
                return
        except Exception:
            continue
    if await _click_exact(page, ("Add sound", "添加音乐", "Replace", "Change sound", "替换", "更换")):
        await page.wait_for_timeout(300)
        return
    screenshot = None
    try:
        screenshot = await page.screenshot(path=None)
    except Exception:
        pass
    raise RuntimeError("TikTok 图文页未找到添加音乐按钮" + (f"（截图已生成）" if screenshot else ""))


async def close_music_picker(page) -> bool:
    """Return to the editor so opening the picker again generates fresh requests."""
    search = page.locator(_MUSIC_SEARCH_INPUT)
    dialog = page.get_by_role("dialog").filter(has=search)
    button = dialog.locator('[class*="MusicPickerView__header"] button')
    try:
        if await button.count() != 1:
            return False
        await button.click(timeout=2000)
        await search.first.wait_for(state="hidden", timeout=2000)
    except Exception:
        return False
    return True


async def select_music_source_tab(page, source: str) -> bool:
    labels = MUSIC_SOURCE_LABELS.get(source)
    if not labels:
        raise ValueError(f"不支持的 TikTok 音乐分类: {source}")
    picker = page.get_by_role("dialog").filter(has=page.locator(_MUSIC_SEARCH_INPUT))
    return await _click_exact(picker if await picker.count() == 1 else page, labels)


async def prepare_photo_editor(page, image_paths: list[str]) -> None:
    """Open the photo editor, attaching the selected photos for recommendations."""
    await page.goto(TIKTOK_PHOTO_EDITOR_URL, wait_until="commit", timeout=60000)
    if image_paths:
        image_input = page.locator('input[type="file"][accept*="image" i]').first
        try:
            await image_input.wait_for(state="attached", timeout=30000)
        except Exception as exc:
            raise TimeoutError("TikTok 图文入口加载超时，未出现图片上传控件") from exc
        await image_input.set_input_files(image_paths)
        count = len(image_paths)
        uploaded = re.compile(rf"(?<!\d){count}\s*(?:photos?\s+uploaded\b|张照片)", re.I)
        try:
            await page.get_by_text(uploaded).first.wait_for(
                state="visible", timeout=PHOTO_EDITOR_TIMEOUT_SECONDS * 1000,
            )
        except Exception as exc:
            raise TimeoutError("TikTok 图文编辑器未确认图片已上传") from exc

    add_sound = re.compile(r"^(Add sound|添加音乐)$", re.I)
    try:
        await page.get_by_text(add_sound).first.wait_for(state="visible", timeout=30000)
    except Exception as exc:
        raise TimeoutError("TikTok 图文编辑器加载超时，未出现音乐入口") from exc


async def _scroll_music_panel(page) -> None:
    await page.evaluate(
        """
        () => {
          const nodes = Array.from(document.querySelectorAll('*'));
          for (const node of nodes) {
            const style = getComputedStyle(node);
            const canScroll = /(auto|scroll)/.test(style.overflowY || '') && node.scrollHeight > node.clientHeight + 20;
            if (canScroll) node.scrollTop = node.scrollHeight;
          }
        }
        """
    )
    await page.wait_for_timeout(500)


async def _fetch_next_page(page, request_url: str, cursor: str) -> dict[str, Any] | None:
    if not request_url or not cursor:
        return None
    next_url = _replace_cursor(request_url, cursor)
    try:
        return await page.evaluate(
            """
            async (url) => {
              const response = await fetch(url, { credentials: 'include' });
              if (!response.ok) return null;
              return await response.json();
            }
            """,
            next_url,
        )
    except Exception:
        return None


async def read_music_list(
    page, source: str = "all", limit: int = 50, *, fresh_response_timeout: float | None = None,
) -> dict[str, Any]:
    """Read one or all TikTok photo music sources from the live page."""

    source_key = str(source or "all").strip().lower()
    sources = tuple(MUSIC_SOURCE_LABELS) if source_key == "all" else (source_key,)
    if any(item not in MUSIC_SOURCE_LABELS for item in sources):
        raise ValueError("不支持的 TikTok 音乐分类")
    limit = max(1, min(int(limit or 20), 100))

    items: list[dict[str, Any]] = []
    by_source: dict[str, list[dict[str, Any]]] = {key: [] for key in sources}
    async with _music_network_capture(page) as (requests, responses):
        await open_music_picker(page)
        for current_source in sources:
            if current_source != "recommend":
                await select_music_source_tab(page, current_source)
            # The picker can return the first page before the click finishes.
            entry = await _wait_response(
                responses, current_source, page=page, cursor="0", timeout_seconds=fresh_response_timeout,
            )
            if entry is None or not _successful_music_response(entry["status"], entry["body"]):
                if fresh_response_timeout is not None:
                    raise RuntimeError("TikTok 音乐面板未返回新的歌单")
                continue
            collected: list[dict[str, Any]] = []
            seen_cursors: set[str] = set()
            page_entry = entry
            page_count = 0
            while page_entry and page_count < 6:
                body = page_entry.get("body") or {}
                for raw in _response_items(body):
                    normalized = normalize_music_item(raw, current_source)
                    if normalized and normalized["music_id"] not in {item["music_id"] for item in collected}:
                        collected.append(normalized)
                if len(collected) >= limit or not _has_more(body):
                    break
                cursor = _next_cursor(body)
                if not cursor or cursor in seen_cursors:
                    break
                seen_cursors.add(cursor)
                await _scroll_music_panel(page)
                native_pagination = any(
                    request["source"] == current_source and _request_cursor(request["url"]) == cursor
                    for request in requests
                )
                if native_pagination:
                    page_entry = await _wait_response(responses, current_source, cursor=cursor)
                    if page_entry is None or not _successful_music_response(page_entry["status"], page_entry["body"]):
                        break
                else:
                    request_url = next(
                        (request["url"] for request in reversed(requests) if request["source"] == current_source),
                        entry["url"],
                    )
                    next_body = await _fetch_next_page(page, request_url, cursor)
                    if not _successful_music_response(200, next_body):
                        break
                    page_entry = {"body": next_body}
                page_count += 1
            by_source[current_source] = collected[:limit]
            items.extend(collected[:limit])
    # ``music_id`` can be present in more than one source.  Preserve source so
    # the publish path never silently changes the selected category.
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        key = (str(item["source"]), str(item["music_id"]))
        if key not in seen:
            deduped.append(item)
            seen.add(key)
    return {"items": deduped, "total": len(deduped), "sources": by_source}


def _normalize_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _music_identity(music: dict[str, Any]) -> tuple[str, str, int]:
    return (
        _normalize_text(music.get("music_name")),
        _normalize_text(music.get("music_author")),
        int(music.get("duration") or 0),
    )


def _row_details(row):
    match = re.fullmatch(r"\s*(\d+):([0-5]\d)(?:\s*[·•]\s*(.*))?\s*", row["desc"])
    author = _normalize_text(match[3]) if match else ""
    duration = int(match[1]) * 60 + int(match[2]) if match else 0
    return (_normalize_text(row["title"]), author, duration), row["id"].strip()


async def _music_rows(page):
    details = await page.locator(_MUSIC_ROWS).evaluate_all(f"rows => rows.map({_MUSIC_ROW_DETAILS})")
    return [_row_details(row) for row in details]


async def _wait_for_music_rows(page, songs, previous_rows, *, target_id="", previous_elements=()):
    expected = Counter(_music_identity(song) for song in songs)
    previous = Counter(previous_rows)
    target_identity = next((_music_identity(song) for song in songs if song["music_id"] == target_id), None)
    deadline = asyncio.get_running_loop().time() + MUSIC_RENDER_TIMEOUT_SECONDS
    while asyncio.get_running_loop().time() < deadline:
        rows = await _music_rows(page)
        if target_id and any(row_id == target_id for _, row_id in rows):
            return rows
        rendered = Counter(identity for identity, _ in rows)
        # Studio may render only a subset of the active category at a time.
        # Require the target among rows accounted for by that category's reply.
        matches_response = target_identity in rendered and rendered <= expected if target_id else expected <= rendered
        if expected and matches_response:
            if Counter(rows) != previous:
                return rows
            # Two categories can display identical labels. Accept a newly
            # rendered list even when the labels did not visibly change.
            if previous_elements and not await page.locator(_MUSIC_ROWS).evaluate_all(
                "(rows, previous) => rows.some(row => previous.includes(row))", list(previous_elements)
            ):
                return rows
        await page.wait_for_timeout(100)
    return []


async def _music_form_cards(page, name):
    """Find the small editor card that contains both this title and Replace."""
    return await page.get_by_role("button", name=_MUSIC_REPLACE).evaluate_all(
        r"""(buttons, name) => {
          const normalize = text => (text || '').replace(/\s+/g, ' ').trim();
          const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
          return buttons.filter(visible).flatMap(button => {
            let card = button.parentElement;
            for (let depth = 0; card && depth < 5; depth++, card = card.parentElement) {
              if (card.matches('body, html, [role="dialog"]')
                  || card.querySelector('input, textarea, [contenteditable="true"], [class*="MusicPanelMusicItem__content"]')) {
                break;
              }
              const labels = [...card.querySelectorAll('*')].filter(visible)
                .map(el => normalize(el.innerText));
              if (!labels.includes(normalize(name))) continue;
              const idSelector = '[data-music-id], [data-sound-id]';
              const tagged = card.closest(idSelector) || card.querySelector(idSelector);
              const id = tagged?.getAttribute('data-music-id') || tagged?.getAttribute('data-sound-id') || '';
              const desc = labels.find(text => /^\d+:[0-5]\d(?:\s*[·•]\s*.+)?$/.test(text)) || '';
              return [{title: name, desc, id}];
            }
            return [];
          });
        }""",
        name,
    )


async def verify_music_on_form(page, music: dict[str, Any], *, previous_cards=None) -> str:
    """Return the observed form ID, or an empty string for a confirmed text-only card."""
    music_id = music["music_id"]
    name = music["music_name"]
    _, author, duration = _music_identity(music)
    search = page.locator(_MUSIC_SEARCH_INPUT).first
    deadline = asyncio.get_running_loop().time() + MUSIC_RENDER_TIMEOUT_SECONDS
    while asyncio.get_running_loop().time() < deadline:
        if not await search.is_visible():
            cards = await _music_form_cards(page, name)
            if len(cards) == 1:
                (_, displayed_author, displayed_duration), form_id = _row_details(cards[0])
                if form_id == music_id:
                    return form_id
                if (
                    not form_id
                    and music.get("verification") != "form_id"
                    and cards != previous_cards
                    and (not author or not displayed_author or displayed_author == author)
                    and (not cards[0]["desc"] or not duration or displayed_duration == duration)
                ):
                    return ""
        await page.wait_for_timeout(100)
    raise RuntimeError("TikTok 发布页未确认挂载所选音乐，已停止发布，请重新选择背景音乐")


async def _apply_music(page, target, songs, previous_rows, previous_elements):
    """Bind the response ID to one row before clicking its Use button."""
    music_id = target["music_id"]
    rows = await _wait_for_music_rows(
        page, songs, previous_rows, target_id=music_id, previous_elements=previous_elements,
    )
    indexes = [i for i, (_, row_id) in enumerate(rows) if row_id == music_id]
    if not indexes:
        identity = _music_identity(target)
        equivalent_ids = {song["music_id"] for song in songs if _music_identity(song) == identity}
        if equivalent_ids != {music_id}:
            return None
        indexes = [i for i, (row_identity, _) in enumerate(rows) if row_identity == identity]
        if len(indexes) != 1 or rows[indexes[0]][1]:
            return None
    if len(indexes) != 1:
        return None

    index = indexes[0]
    previous_cards = await _music_form_cards(page, target["music_name"])
    row_locator = page.locator(_MUSIC_ROWS).nth(index)
    row = await row_locator.element_handle(timeout=5000)
    await row.scroll_into_view_if_needed(timeout=5000)
    if _row_details(await row.evaluate(_MUSIC_ROW_DETAILS)) != rows[index]:
        return None
    if not rows[index][1]:
        if rows[index] in previous_rows and previous_elements and await row.evaluate(
            "(el, previous) => previous.includes(el)", list(previous_elements)
        ):
            return None
        if Counter(await _music_rows(page)) != Counter(rows):
            return None
    # Studio puts the Use label inside a child element of the button.
    # Its accessible name works for both nested and plain button labels.
    buttons = await row_locator.get_by_role("button", name=_MUSIC_USE).element_handles()
    if len(buttons) != 1 or not await buttons[0].evaluate("(button, row) => row.contains(button)", row):
        raise RuntimeError("TikTok 已定位所选音乐，但无法确认唯一的「使用」按钮，已停止发布")
    await buttons[0].click(timeout=5000)

    form_id = await verify_music_on_form(page, target, previous_cards=previous_cards)
    return {
        "music_id": music_id,
        "music_name": target["music_name"],
        "music_author": target["music_author"],
        "duration": target["duration"],
        "source": target["source"],
        "verification": "form_id" if form_id else "response_id_and_music_card",
        "verified": True,
    }


def _successful_music_response(status, body):
    return (
        200 <= status < 300
        and isinstance(body, dict)
        and body.get("status_code", 0) in (0, "0")
        and body.get("statusCode", 0) in (0, "0")
    )


async def select_music_from_source(page, music: dict[str, Any], *, max_pages: int = 6) -> dict[str, Any]:
    """Select the saved music ID inside its original Studio category."""
    music_id = str(music.get("music_id") or "").strip()
    name = str(music.get("music_name") or "").strip()
    source = str(music.get("source") or "").strip().lower()
    if not music_id or not name or source not in MUSIC_SOURCE_LABELS:
        raise RuntimeError("TikTok 所选音乐缺少音乐 ID、名称或分类，请重新选择背景音乐")
    source_name = _SOURCE_DISPLAY_NAMES[source]

    async with _music_network_capture(page) as (_, responses):
        previous_rows = await _music_rows(page)
        previous_elements = await page.locator(_MUSIC_ROWS).element_handles()
        response_start = 0
        await open_music_picker(page)
        await page.locator(_MUSIC_SEARCH_INPUT).first.wait_for(state="visible", timeout=10000)
        if source != "recommend":
            previous_rows = await _music_rows(page)
            previous_elements = await page.locator(_MUSIC_ROWS).element_handles()
            response_start = len(responses)
        if not await select_music_source_tab(page, source):
            raise RuntimeError(f"未找到 TikTok「{source_name}」音乐标签，已停止发布")

        cursor = "0"
        seen_cursors = {cursor}
        songs = []
        for page_index in range(max_pages):
            entry = await _wait_response(
                responses, source, start=response_start, page=page, cursor=cursor,
                timeout_seconds=None if page_index == 0 else 5.0,
            )
            if entry is None:
                raise RuntimeError(f"TikTok「{source_name}」音乐列表未返回，已停止发布，请稍后重试")
            if not _successful_music_response(entry["status"], entry["body"]):
                raise RuntimeError(f"TikTok「{source_name}」音乐列表返回异常，已停止发布，请稍后重试")
            body = entry["body"]
            songs.extend(
                song for item in _response_items(body)
                if (song := normalize_music_item(item, source)) is not None
            )
            target = next((song for song in songs if song["music_id"] == music_id), None)
            if target is not None:
                evidence = await _apply_music(page, target, songs, previous_rows, previous_elements)
                if evidence is not None:
                    return evidence
                raise RuntimeError(
                    f"TikTok「{source_name}」已返回所选音乐 ID，但无法唯一确认页面条目，已停止发布，请重新选择背景音乐"
                )

            cursor = _next_cursor(body)
            if page_index + 1 == max_pages or not _has_more(body) or not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
            # Only scroll the list and consume the reply generated by Studio;
            # a separately fetched page does not establish what is rendered.
            if not await _wait_for_music_rows(page, songs, previous_rows, previous_elements=previous_elements):
                raise RuntimeError(f"TikTok「{source_name}」音乐列表未加载完成，已停止发布，请稍后重试")
            await _scroll_music_panel(page)

    raise RuntimeError(f"TikTok「{source_name}」列表中未找到所选音乐版本，已停止发布，请重新选择背景音乐")


__all__ = [
    "MUSIC_SOURCE_LABELS",
    "normalize_music_item",
    "prepare_photo_editor",
    "read_music_list",
    "select_music_from_source",
    "verify_music_on_form",
]
