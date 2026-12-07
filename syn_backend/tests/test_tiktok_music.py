from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlparse

import pytest

from platforms.tiktok import music as music_module
from platforms.tiktok.music import (
    _has_more,
    _next_cursor,
    _replace_cursor,
    _source_for_path,
    normalize_music_item,
)


def test_tiktok_music_normalization_uses_stable_id_and_play_url():
    item = normalize_music_item(
        {
            "id_str": "7701223680861243419",
            "title": "Falling Petals",
            "author": "Marcus Blige",
            "duration": 60,
            "play_url": {"url_list": ["https://cdn.example/audio.mp3"]},
            "cover_medium": {"url_list": ["https://cdn.example/cover.jpg"]},
            "is_pgc": True,
        },
        "recommend",
    )

    assert item == {
        "music_id": "7701223680861243419",
        "music_name": "Falling Petals",
        "music_author": "Marcus Blige",
        "duration": 60,
        "source": "recommend",
        "play_url": "https://cdn.example/audio.mp3",
        "cover_url": "https://cdn.example/cover.jpg",
        "user_count": 0,
        "is_original_sound": False,
        "is_commerce_music": False,
        "is_pgc": True,
    }


def test_tiktok_music_source_paths_are_distinct():
    assert _source_for_path("/aweme/v1/music/recommend/by/video/") == "recommend"
    assert _source_for_path("/api/user/collect/music_list/") == "fav"
    assert _source_for_path("/aweme/v1/music/detail/list/") == "recent"
    assert _source_for_path("/api/user/collect/video_list/") is None


def test_tiktok_music_pagination_accepts_both_boolean_spellings():
    assert _has_more({"has_more": 1}) is True
    assert _has_more({"hasMore": True}) is True
    assert _has_more({"has_more": 0}) is False
    assert _next_cursor({"cursor": 40}) == "40"

    url = "https://www.tiktok.com/aweme/v1/music/recommend/by/video/?cursor=0&count=20"
    assert "cursor=40" in _replace_cursor(url, "40")


_UPLOAD_PAGE = "https://www.tiktok.com/tiktokstudio/upload/post/photo"
_TARGET = {"id_str": "7701223680861243419", "title": "Falling Petals", "author": "Test artist", "duration": 60}
_OTHER_VERSION = {**_TARGET, "id_str": "7701223680861243420", "duration": 65}
_SAME_METADATA = {**_TARGET, "id_str": "7701223680861243421"}
_UNRELATED = {**_OTHER_VERSION, "title": "Different song"}


def test_tiktok_music_list_uses_first_page_already_captured(monkeypatch):
    responses = []

    @asynccontextmanager
    async def capture(_page):
        yield [], responses

    def respond(source, query, song):
        responses.append({
            "source": source,
            "url": f"https://www.tiktok.com/example/?{query}",
            "status": 200,
            "body": {"music_list": [song]},
        })

    async def open_picker(_page):
        respond("recommend", "cursor=20", _UNRELATED)
        respond("recommend", "cursor=0", _TARGET)

    async def select_tab(_page, source):
        query = "cursor=0" if source == "fav" else "aid=1988"
        respond(source, query, _TARGET)
        return True

    monkeypatch.setattr(music_module, "_music_network_capture", capture)
    monkeypatch.setattr(music_module, "open_music_picker", open_picker)
    monkeypatch.setattr(music_module, "select_music_source_tab", select_tab)
    monkeypatch.setattr(music_module, "page_sleep", AsyncMock(
        side_effect=AssertionError("The first-page response was already captured")
    ))

    result = asyncio.run(music_module.read_music_list(object()))

    assert [(item["source"], item["music_id"]) for item in result["items"]] == [
        (source, _TARGET["id_str"]) for source in ("recommend", "fav", "recent")
    ]


def test_tiktok_music_list_consumes_the_page_requested_by_studio(monkeypatch):
    requests, responses = [], []

    @asynccontextmanager
    async def capture(_page):
        yield requests, responses

    async def respond(_page, cursor, song, has_more):
        url = f"https://www.tiktok.com/aweme/v1/music/recommend/by/video/?cursor={cursor}"
        requests.append({"source": "recommend", "url": url})
        responses.append({
            "source": "recommend", "url": url, "status": 200,
            "body": {"music_list": [song], "has_more": has_more, "cursor": 20},
        })

    duplicate_fetch = AsyncMock(side_effect=AssertionError("Studio already requested this page"))
    monkeypatch.setattr(music_module, "_music_network_capture", capture)
    monkeypatch.setattr(music_module, "open_music_picker", lambda page: respond(page, 0, _TARGET, True))
    monkeypatch.setattr(music_module, "_scroll_music_panel", lambda page: respond(page, 20, _OTHER_VERSION, False))
    monkeypatch.setattr(music_module, "_fetch_next_page", duplicate_fetch)

    result = asyncio.run(music_module.read_music_list(object(), "recommend"))

    assert [item["music_id"] for item in result["items"]] == [_TARGET["id_str"], _OTHER_VERSION["id_str"]]
    duplicate_fetch.assert_not_awaited()


def test_tiktok_music_editor_reuses_only_compatible_sessions(monkeypatch, tmp_path):
    from myUtils import fingerprint_policy
    from playwright_worker import worker

    opened, closed = [], []
    image = tmp_path / "photo.jpg"
    image.write_bytes(b"photo")

    @asynccontextmanager
    async def open_editor(_req, _paths, _network):
        page = SimpleNamespace(is_closed=lambda: False)
        opened.append(page)
        try:
            yield page
        finally:
            closed.append(page)

    monkeypatch.setattr(worker, "_tiktok_music_editor", None)
    monkeypatch.setattr(worker, "_tiktok_music_editor_lock", asyncio.Lock())
    monkeypatch.setattr(worker, "_open_tiktok_music_editor", open_editor)
    monkeypatch.setattr(fingerprint_policy, "get_fingerprint_policy", lambda *_: {})
    read = AsyncMock(return_value={"items": [], "total": 0})
    monkeypatch.setattr(music_module, "read_music_list", read)
    monkeypatch.setattr(music_module, "close_music_picker", AsyncMock(return_value=True))

    async def exercise():
        request = worker.TikTokMusicListRequest(account_id="account", storage_state={"cookies": []})

        async def get(source, paths=(), network=None):
            _, reused = await worker._read_tiktok_music(request, source, list(paths), network or {})
            return reused

        try:
            assert not await get("fav")
            assert await get("recent")
            read.assert_awaited_with(opened[0], "recent", request.limit, fresh_response_timeout=8)
            assert not await get("recommend", [str(image)])
            assert await get("recommend", [str(image)])
            image.write_bytes(b"different photo")
            assert not await get("recommend", [str(image)])
            assert not await get("fav", network={"mode": "new-network"})
            worker._tiktok_music_editor.expires_at = 0
            assert not await get("fav", network={"mode": "new-network"})
            read.side_effect = [RuntimeError("missing new response"), {"items": [], "total": 0}]
            assert not await get("fav", network={"mode": "new-network"})
        finally:
            await worker._close_tiktok_music_editor()

    asyncio.run(exercise())
    assert len(opened) == len(closed) == 6
    assert all(page is finished for page, finished in zip(opened, closed))


@pytest.mark.parametrize("paths", [[], ["one.jpg", "two.png"]])
def test_tiktok_music_editor_waits_for_only_the_required_controls(paths):
    image_input = SimpleNamespace(wait_for=AsyncMock(), set_input_files=AsyncMock())
    label = SimpleNamespace(wait_for=AsyncMock())
    page = SimpleNamespace(
        goto=AsyncMock(),
        locator=Mock(return_value=SimpleNamespace(first=image_input)),
        get_by_text=Mock(return_value=SimpleNamespace(first=label)),
    )

    asyncio.run(music_module.prepare_photo_editor(page, paths))

    page.goto.assert_awaited_once_with(music_module.TIKTOK_PHOTO_EDITOR_URL, wait_until="commit", timeout=60000)
    if paths:
        image_input.set_input_files.assert_awaited_once_with(paths)
        uploaded_label = page.get_by_text.call_args_list[0].args[0]
        assert uploaded_label.search("2 photos uploaded")
        assert uploaded_label.search("已上传 2 张照片")
        assert not uploaded_label.search("12 photos uploaded")
        assert not uploaded_label.search("0 photos uploaded")
    else:
        page.locator.assert_not_called()
        image_input.set_input_files.assert_not_awaited()
    assert page.get_by_text.call_args.args[0].fullmatch("Add sound")


_PICKER_HTML = """<!doctype html><meta charset="utf-8">
<button id="add">Add sound</button>
<div id="card"></div>
<div id="events" data-use-clicks="[]" data-publish-clicks="0" data-search-actions="0" hidden></div>
<div id="picker" role="dialog" hidden>
  <input placeholder="Search music">
  <button role="tab" id="recommend">For You</button>
  <button role="tab" id="favorites">Favorites</button>
  <button role="tab" id="recent">最近使用</button>
  <div id="list" style="height:60px; overflow:auto"></div>
</div>
<button id="publish">Publish</button>
<script>
const config = __CONFIG__;
const picker = document.querySelector('#picker');
const list = document.querySelector('#list');
const search = picker.querySelector('input');
const events = document.querySelector('#events');
const useClicks = [];
const endpoints = {
  recommend: '/aweme/v1/music/recommend/by/video/',
  fav: '/api/user/collect/music_list/',
  recent: '/aweme/v1/music/detail/list/'
};
let cursor, loading, source = 'recommend';
function apply(song) {
  useClicks.push(song.id_str);
  events.dataset.useClicks = JSON.stringify(useClicks);
  events.dataset.usedSource = source;
  picker.hidden = true;
  const card = document.querySelector('#card');
  if (config.case === 'no-music-card') {
    card.innerHTML = '<input><strong>Falling Petals</strong><button>Replace</button>';
    return;
  }
  if (config.case !== 'text-only') {
    card.dataset.musicId = config.case === 'wrong-form-id' ? 'incorrect-id' : song.id_str;
  }
  card.innerHTML = '<strong></strong><div></div><button>Replace</button>';
  card.querySelector('strong').textContent = song.title;
  card.querySelector('div').textContent = durationLabel(song) + ' · ' + song.author;
  document.querySelector('#add').hidden = true;
}
function durationLabel(song) {
  return Math.floor(song.duration / 60) + ':' + String(song.duration % 60).padStart(2, '0');
}
function render(songs, append) {
  if (!append) list.replaceChildren();
  for (const song of songs) {
    const row = document.createElement('div');
    row.className = 'MusicPanelMusicItem__content';
    row.style.minHeight = '90px';
    if (config.case === 'row-id') row.dataset.musicId = song.id_str;
    row.innerHTML = '<span class="infoBasicTitle"></span><div class="infoBasicDesc"></div><button><div></div><div><span>Use</span></div></button>';
    row.querySelector('span').textContent = song.title;
    row.querySelector('.infoBasicDesc').textContent = durationLabel(song) + ' · ' + song.author;
    row.querySelector('button').onclick = () => apply(song);
    list.append(row);
  }
}
async function loadCategory(next = '0') {
  loading = true;
  const currentSource = source;
  const endpoint = endpoints[currentSource] + (currentSource === 'recent' ? '?aid=1988' : '?cursor=' + next);
  const result = await (await fetch(endpoint, {method: currentSource === 'recent' ? 'POST' : 'GET'})).json();
  if (source !== currentSource) return;
  if (currentSource === 'recent') await new Promise(resolve => setTimeout(resolve, 200));
  if (currentSource !== 'recent' || config.case !== 'recent-stale') {
    let songs = result.music_list;
    if (currentSource === 'fav') {
      songs = result.musicList.map(({music}) => ({
        id_str: music.id, title: music.title, author: music.authorName, duration: music.duration
      }));
    }
    if (currentSource === 'recent' && config.case === 'recent-filtered') songs = songs.slice(0, 1);
    render(songs, next !== '0');
  }
  cursor = result.has_more ? result.cursor : null;
  loading = false;
}
document.querySelector('#add').onclick = () => { picker.hidden = false; loadCategory(); };
document.querySelector('#recommend').onclick = () => { if (source !== 'recommend') { source = 'recommend'; loadCategory(); } };
document.querySelector('#favorites').onclick = () => { source = 'fav'; loadCategory(); };
document.querySelector('#recent').onclick = () => { source = 'recent'; loadCategory(); };
list.onscroll = () => {
  if (!loading && cursor && list.scrollTop + list.clientHeight >= list.scrollHeight - 2) loadCategory(cursor);
};
search.oninput = () => { events.dataset.searchActions++; };
search.onkeydown = event => { if (event.key === 'Enter') events.dataset.searchActions++; };
document.querySelector('#publish').onclick = () => {
  events.dataset.publishClicks = Number(events.dataset.publishClicks) + 1;
  history.replaceState({}, '', '/tiktokstudio/content');
};
</script>"""


@pytest.mark.parametrize(("case", "scheduled", "error", "clicks_use"), [
    ("saved-list", False, None, True),
    ("text-only", False, None, True),
    ("row-id", False, None, True),
    ("paging", False, None, True),
    ("favorite", False, None, True),
    ("recent", False, None, True),
    ("recent-filtered", False, None, True),
    ("recent-not-found", True, "「最近使用」列表中未找到所选音乐版本", False),
    ("recent-stale", False, "无法唯一确认页面条目", False),
    ("missing", False, "未找到所选音乐版本", False),
    ("ambiguous", False, "无法唯一确认页面条目", False),
    ("wrong-form-id", False, "未确认挂载所选音乐", True),
    ("no-music-card", False, "未确认挂载所选音乐", True),
    ("form-reset", True, "未确认挂载所选音乐", True),
    ("missing-id", True, "缺少音乐 ID", False),
])
def test_tiktok_photo_publish_requires_original_music(monkeypatch, case, scheduled, error, clicks_use):
    from config.conf import LOCAL_CHROME_PATH
    from uploader.tk_uploader.main_chrome import TiktokVideo
    from utils.playwright_provider import async_playwright

    if not LOCAL_CHROME_PATH or not Path(LOCAL_CHROME_PATH).is_file():
        pytest.skip("Local Chromium required for offline TikTok Studio regression")
    monkeypatch.setattr(music_module, "MUSIC_RENDER_TIMEOUT_SECONDS", 1.5)
    monkeypatch.setattr(music_module, "MUSIC_RESPONSE_TIMEOUT_SECONDS", 2.0)
    requests = []
    source = "recent" if case.startswith("recent") else "fav" if case == "favorite" else "recommend"

    async def handle(route):
        url = urlparse(route.request.url)
        if url.path == "/tiktokstudio/upload/post/photo":
            html = _PICKER_HTML.replace("__CONFIG__", json.dumps({"case": case}))
            await route.fulfill(content_type="text/html; charset=utf-8", body=html)
            return
        if "/search/music/" in url.path:
            requests.append("search")
            await route.abort()
            return
        if url.path == "/aweme/v1/music/detail/list/":
            assert route.request.method == "POST" and "cursor" not in parse_qs(url.query)
            requests.append(("recent", "0"))
            if case == "recent-not-found":
                songs = [_OTHER_VERSION]
            elif case == "recent-filtered":
                songs = [_TARGET, _UNRELATED]
            else:
                songs = [_TARGET]
            body = {"status_code": 0, "music_list": songs}
        elif url.path in {"/aweme/v1/music/recommend/by/video/", "/api/user/collect/music_list/"}:
            cursor = parse_qs(url.query)["cursor"][0]
            category = "fav" if "/collect/" in url.path else "recommend"
            requests.append((category, cursor))
            has_more = case == "paging" and cursor == "0"
            if case in {"recent", "recent-stale"}:
                songs = [_SAME_METADATA]
            elif case == "recent-not-found":
                songs = [_TARGET]
            elif case in {"missing", "recent-filtered"} or has_more or (case == "favorite" and category != "fav"):
                songs = [_UNRELATED]
            elif case == "ambiguous":
                songs = [_TARGET, _SAME_METADATA]
            else:
                songs = [_TARGET, _SAME_METADATA if case == "row-id" else _OTHER_VERSION]
            if category == "fav":
                body = {
                    "statusCode": 0,
                    "status_code": 0,
                    "cursor": 0,
                    "hasMore": False,
                    "musicList": [
                        {"music": {
                            "id": song["id_str"],
                            "title": song["title"],
                            "authorName": song["author"],
                            "duration": song["duration"],
                            "playUrl": "https://cdn.example/favorite.mp3",
                            "coverMedium": "https://cdn.example/favorite.jpg",
                        }}
                        for song in songs
                    ],
                }
            else:
                body = {"status_code": 0, "music_list": songs, "cursor": "20", "has_more": has_more}
        else:
            await route.abort()
            return
        await route.fulfill(content_type="application/json", body=json.dumps(body))

    async def exercise():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=LOCAL_CHROME_PATH, headless=True)
            try:
                page = await browser.new_page()
                await page.route("**/*", handle)
                if case == "favorite":
                    await page.goto(_UPLOAD_PAGE)
                    result = await music_module.read_music_list(page, "fav")
                    assert [item["music_id"] for item in result["items"]] == [_TARGET["id_str"], _OTHER_VERSION["id_str"]]
                    favorite = result["items"][0]
                    assert favorite["source"] == "fav"
                    assert favorite["music_author"] == _TARGET["author"]
                    assert favorite["play_url"] == "https://cdn.example/favorite.mp3"
                    assert favorite["cover_url"] == "https://cdn.example/favorite.jpg"
                    assert requests.count(("fav", "0")) == 1
                    assert "search" not in requests
                    requests.clear()
                music = {
                    "music_id": "" if case == "missing-id" else _TARGET["id_str"],
                    "music_name": _TARGET["title"],
                    "music_author": _TARGET["author"],
                    "duration": _TARGET["duration"],
                    "source": source,
                }
                uploader = TiktokVideo(
                    "Offline photo", "fixture.png", [], datetime(2030, 1, 1) if scheduled else 0,
                    "unused.json", content_type="image", image_paths=["fixture.png"], music=music,
                )
                # Keep the real music and publish gate code. Stub file upload and
                # scheduling controls, and make the final click a local button.
                uploader.goto_upload_page = lambda page: page.goto(_UPLOAD_PAGE)
                uploader._build_account_fingerprint_context_options = lambda: {}
                for method in (
                    "allow_cookie_banner", "wait_for_photo_upload_controls", "select_photo_files",
                    "wait_for_photo_editor", "fill_photo_metadata", "dismiss_publish_blockers",
                    "disable_publish_checks", "set_schedule_time", "scroll_to_publish_controls",
                    "verify_tiktok_publish_result",
                ):
                    setattr(uploader, method, AsyncMock())
                uploader.schedule_publish_button_ready = AsyncMock(return_value=True)
                uploader.get_last_video_id = AsyncMock(return_value="offline-result")
                uploader.click_publish = uploader.click_primary_publish_button = (
                    lambda page: page.get_by_role("button", name="Publish").click()
                )

                async def before_publish(page, label):
                    if case == "form-reset" and label == "before_publish_click":
                        await page.locator("#card").evaluate("el => el.dataset.musicId = 'changed-id'")

                uploader.save_debug_screenshot = before_publish
                context = SimpleNamespace(
                    new_page=AsyncMock(return_value=page), storage_state=AsyncMock(), close=AsyncMock(),
                )
                client_browser = SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock())
                local_playwright = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=client_browser)))
                if error:
                    with pytest.raises(RuntimeError, match=error):
                        await uploader.upload(local_playwright)
                else:
                    result = await uploader.upload(local_playwright)
                    assert result["music"]["music_id"] == _TARGET["id_str"]
                    assert result["music"]["verified"] is True
                    assert result["music"]["verification"] == (
                        "response_id_and_music_card" if case == "text-only" else "form_id"
                    )
                events = page.locator("#events")
                assert json.loads(await events.get_attribute("data-use-clicks")) == (
                    [_TARGET["id_str"]] if clicks_use else []
                )
                assert await events.get_attribute("data-publish-clicks") == ("0" if error else "1")
                assert await events.get_attribute("data-search-actions") == "0"
                if clicks_use:
                    assert await events.get_attribute("data-used-source") == source
            finally:
                await browser.close()

    asyncio.run(exercise())
    assert "search" not in requests
    if case == "paging":
        assert ("recommend", "20") in requests
    if case == "favorite":
        assert ("fav", "0") in requests
    if case.startswith("recent"):
        assert ("recent", "0") in requests
