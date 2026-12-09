"""Offline browser regression: exact source/ID, paging, Use and form proof."""
import asyncio
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from platforms.douyin.music import MUSIC_PAGE_URL, select_music_from_source, verify_music_on_form


PAGE = """<!doctype html><meta charset="utf-8">
<style>.music-collection-container-test{height:125px;overflow-y:auto}
.card-wrapper-test{height:100px}.apply-btn-test{visibility:hidden}
.card-wrapper-test:hover .apply-btn-test{visibility:visible}</style>
<span>选择音乐</span><div class="container-right-test"><span class="action-test" onclick="openPicker()">选择音乐</span></div>
<input placeholder="搜索音乐" oninput="fetch('/forbidden-search')">
<div id="applied" data-picked=""></div><div id="drawer"></div>
<button onclick="fetch('/forbidden-publish')">发布</button>
<script>
let currentSource, currentCategory, nextCursor, hasMore, busy = false, loaded = [];
async function load(source, category, cursor) {
  busy = true;
  const response = await fetch('/web/api/media/music/list?type='+source+'&category_id='+category+'&cursor='+cursor);
  const body = await response.json();
  loaded = cursor === '0' ? body.songs : [...loaded, ...body.songs];
  currentSource = source; currentCategory = category;
  nextCursor = body.cursor; hasMore = body.has_more;
  const container = document.querySelector('.music-collection-container-test');
  container.innerHTML = [...loaded].reverse().map((song, i) =>
    `<div class="card-wrapper-test"><div class="song-name-test">${song.music_name}</div>
    <span class="song-author">${song.music_author}</span><span class="song-duration">00:28</span>
    <button class="apply-btn-test" onclick="applySong(${loaded.length-i-1})">使用</button></div>`).join('');
  busy = false;
}
function select(source, category) {
  document.querySelectorAll('[role=tab]').forEach(e =>
    e.setAttribute('aria-selected', String(e.dataset.scrollkey.startsWith(source+'-'))));
  load(source,category,'0');
}
function openPicker() {
  drawer.innerHTML = `<div role="tab" data-scrollkey="recommend-1-bar" aria-selected="true">推荐</div>
    <div role="tab" data-scrollkey="rank-111-bar" aria-selected="false" onclick="select('rank','111')">热门榜</div>
    <div role="tab" data-scrollkey="fav-1-bar" aria-selected="false" onclick="select('fav','1')">收藏</div>
    <div class="music-collection-container-test" onscroll="if(!busy&&hasMore&&this.scrollTop+this.clientHeight>=this.scrollHeight-3)load(currentSource,currentCategory,nextCursor)"></div>`;
  load('recommend','1','0');
}
function applySong(index) {
  const song = loaded[index];
  applied.dataset.picked = song.music_id;
  applied.innerHTML = `<span class="sub-desc-title-test">${location.hash==='#mismatch' ? '挂载了错误音乐' : song.music_name}</span>
    <span class="sub-desc-duration-test">00:28</span>`;
  document.querySelector('.action-test').textContent = '修改音乐';
  drawer.innerHTML = '';
}
</script>"""


async def exercise(mode='normal', source='recommend', max_pages=2, *, render_delay_ms=0,
                   suppress_render=False, suppress_next_request=False, abort_next_response=False):
    from config.conf import LOCAL_CHROME_PATH
    from utils.playwright_provider import async_playwright
    if not LOCAL_CHROME_PATH or not Path(LOCAL_CHROME_PATH).is_file():
        pytest.skip('Local Chromium required for offline UI regression')

    target = {"music_id": "target-id", "music_name": "@测试作者创作的原声",
              "music_author": "测试作者", "duration": 28}
    same_name_other_author = {**target, "music_id": "wrong-id", "music_author": "另一位作者"}
    other_song = {**target, "music_id": "unrelated-id", "music_name": "另一首音乐"}
    requests = []
    html = PAGE.replace(
        'const body = await response.json();',
        'const body = await response.json(); ' + (
            'await new Promise(() => {});' if suppress_render else
            f'await new Promise(resolve => setTimeout(resolve, {int(render_delay_ms)}));'
        ),
    )
    if suppress_next_request:
        html = html.replace('if(!busy&&hasMore&&', 'if(false&&')
    if mode == 'prefetched':
        html = html.replace('busy = false;\n}',
                            "busy = false; if(cursor === '0') load(source,category,'20');\n}")

    async def route_request(route):
        parsed = urlparse(route.request.url)
        if parsed.path == '/web/api/media/music/list':
            query = parse_qs(parsed.query)
            cursor = query['cursor'][0]
            requests.append((query['type'][0], query['category_id'][0], cursor))
            if abort_next_response and cursor != '0':
                await route.abort()
                return
            paged = mode in {'paged', 'fourth-page', 'prefetched'}
            target_cursor = '60' if mode == 'fourth-page' else '20'
            songs = [same_name_other_author, {
                **other_song, 'music_id': f'unrelated-{cursor}', 'music_name': f'另一首音乐 {cursor}',
            }]
            if mode not in {'absent', 'page-limit'} and (not paged or cursor == target_cursor):
                songs.append(target)
            if mode == 'ambiguous':
                songs.append({**target, "music_id": "indistinguishable-id"})
            body = {"status_code": 0, "songs": songs, "cursor": str(int(cursor) + 20),
                    "has_more": ((paged and int(cursor) < int(target_cursor))
                                 or mode in {'page-limit', 'found-has-more'})}
            await route.fulfill(content_type='application/json', body=json.dumps(body))
        elif parsed.path.startswith('/forbidden-'):
            raise AssertionError('Selection must not search or publish')
        else:
            await route.fulfill(content_type='text/html', body=html)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=LOCAL_CHROME_PATH, headless=True)
        try:
            page = await browser.new_page()
            await page.route('**/*', route_request)
            await page.goto(MUSIC_PAGE_URL + ('#mismatch' if mode == 'mismatch' else ''))
            music = {**target, 'source': source, 'category_id': '111' if source == 'rank' else '1'}
            try:
                result = await select_music_from_source(page, music, max_pages=max_pages)
            except RuntimeError:
                # Not-found and ambiguous songs must never click Use at all.
                if mode != 'mismatch':
                    assert await page.locator('#applied').get_attribute('data-picked') == ''
                if mode == 'page-limit':
                    assert len(requests) == 1
                raise
            assert await page.locator('#applied').get_attribute('data-picked') == 'target-id'
            assert result['verified'] is True
            assert result['source'] == source
            if mode == 'reset':
                await page.locator('[class*="sub-desc-title-"]').evaluate("el => el.textContent = '表单重绘后变成了其他音乐'")
                await verify_music_on_form(page, result)
            if mode == 'duration-reset':
                await page.locator('[class*="sub-desc-duration-"]').evaluate("el => el.textContent = '00:00'")
                await verify_music_on_form(page, result)
            return requests
        finally:
            await browser.close()


@pytest.mark.parametrize('source', ['recommend', 'rank', 'fav'])
def test_original_audio_selected_from_saved_source_without_search(source):
    requests = asyncio.run(exercise(source=source))
    assert requests[-1][:2] == (source, '111' if source == 'rank' else '1')


def test_scrolls_original_source_until_target_id_is_loaded():
    assert asyncio.run(exercise('paged')) == [('recommend', '1', '0'), ('recommend', '1', '20')]


@pytest.mark.parametrize(('mode', 'error'), [
    ('absent', '未找到所选音乐'),
    ('ambiguous', '无法区分的同名音乐'),
    ('mismatch', '未确认挂载'),
    ('page-limit', '未找到所选音乐'),
    ('reset', '未确认挂载'),
    ('duration-reset', '页面时长 00:00，预期 00:28'),
])
def test_missing_ambiguous_or_unverified_music_stops_selection(mode, error):
    with pytest.raises(RuntimeError, match=error):
        asyncio.run(exercise(mode, max_pages=1 if mode == 'page-limit' else 2))


def test_legacy_task_without_source_requires_reselection():
    with pytest.raises(RuntimeError, match='来源榜单'):
        asyncio.run(select_music_from_source(None, {'music_id': 'old-id'}))


def test_found_id_waits_for_its_row_and_never_fetches_next_page():
    assert asyncio.run(exercise('found-has-more', render_delay_ms=600)) == [
        ('recommend', '1', '0'),
    ]


def test_api_response_before_render_does_not_lose_next_page_request():
    assert asyncio.run(exercise('paged', render_delay_ms=400)) == [
        ('recommend', '1', '0'), ('recommend', '1', '20'),
    ]


def test_waits_for_each_page_render_until_fourth_page_target():
    assert asyncio.run(exercise('fourth-page', max_pages=4, render_delay_ms=400)) == [
        ('recommend', '1', '0'), ('recommend', '1', '20'),
        ('recommend', '1', '40'), ('recommend', '1', '60'),
    ]


def test_prefetched_page_is_reused_without_scrolling_past_its_target():
    assert asyncio.run(exercise('prefetched', render_delay_ms=400)) == [
        ('recommend', '1', '0'), ('recommend', '1', '20'),
    ]


def test_no_dom_render_is_distinct_from_interface_timeout(monkeypatch):
    from platforms.douyin import music
    monkeypatch.setattr(music, 'MUSIC_RENDER_TIMEOUT_SECONDS', 0.4)
    with pytest.raises(RuntimeError, match='列表未渲染完成'):
        asyncio.run(exercise('paged', suppress_render=True))


def test_found_id_without_dom_row_stops_instead_of_turning_page(monkeypatch):
    from platforms.douyin import music
    monkeypatch.setattr(music, 'MUSIC_RENDER_TIMEOUT_SECONDS', 0.4)
    with pytest.raises(RuntimeError, match='接口已找到所选ID'):
        asyncio.run(exercise('found-has-more', suppress_render=True))


def test_next_request_not_triggered_is_reported_explicitly(monkeypatch):
    from platforms.douyin import music
    monkeypatch.setattr(music, 'MUSIC_REQUEST_TIMEOUT_SECONDS', 0.4)
    with pytest.raises(RuntimeError, match='未触发下一页音乐请求'):
        asyncio.run(exercise('paged', suppress_next_request=True))


def test_requested_page_without_response_is_reported_explicitly(monkeypatch):
    from platforms.douyin import music
    monkeypatch.setattr(music, 'MUSIC_RESPONSE_TIMEOUT_SECONDS', 0.6)
    with pytest.raises(RuntimeError, match='音乐接口响应超时'):
        asyncio.run(exercise('paged', abort_next_response=True))
