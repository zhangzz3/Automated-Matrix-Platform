import asyncio
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from platforms.douyin.music import read_music_list


# No platform requests/accounts: exercise a delayed SPA, a non-clickable heading
# with the same name, a response before tab rendering, and dynamic category IDs.
PAGE = """<!doctype html><meta charset="utf-8">
<span>选择音乐</span><div id="form"></div><div id="drawer"></div>
<script>
window.requested = [];
function load(source, category) {
  requested.push(source);
  return fetch('/web/api/media/music/list?type='+source+'&category_id='+category+'&cursor=0');
}
function select(source, category) {
  document.querySelectorAll('[role=tab]').forEach(e =>
    e.setAttribute('aria-selected', String(e.dataset.scrollkey.startsWith(source+'-'))));
  if (source === 'rank') load(source, 'different-ranking');
  load(source, category);
}
function openPicker() {
  load('recommend', '1');
  setTimeout(() => {
    drawer.innerHTML = `<div role="tab" data-scrollkey="recommend-1-bar" aria-selected="true">推荐</div>
      <div role="tab" data-scrollkey="rank-current-hot-bar" aria-selected="false" onclick="select('rank','current-hot')">热门榜</div>
      <div role="tab" data-scrollkey="fav-1-bar" aria-selected="false" onclick="select('fav','1')">收藏</div>`;
  }, 180);
}
setTimeout(() => {
  form.innerHTML = '<div class="container-right-dynamic"><span class="action-dynamic" onclick="openPicker()">选择音乐</span></div>';
}, 180);
</script>"""


async def run_picker(source, *, failure=None, limit=20):
    from config.conf import LOCAL_CHROME_PATH
    from utils.playwright_provider import async_playwright

    if not LOCAL_CHROME_PATH or not Path(LOCAL_CHROME_PATH).is_file():
        pytest.skip("A local Chromium executable is required for the offline UI regression")
    audio_requests = []
    requested = []

    async def route_request(route):
        parsed = urlparse(route.request.url)
        if parsed.path != '/web/api/media/music/list':
            if parsed.path.endswith('.mp3'):
                audio_requests.append(parsed.path)
            await route.fulfill(content_type='text/html', body=PAGE)
            return
        query = parse_qs(parsed.query)
        item_source = query['type'][0]
        requested.append(item_source)
        category = query['category_id'][0]
        body = {"status_code": 0, "songs": [{
            "music_id": "shared-song", "music_name": "测试歌曲", "music_author": "测试作者",
            "duration": 23, "play_url": "https://creator.douyin.com/preview.mp3",
        }, {"music_id": "second-song", "music_name": "另一首"}]}
        if item_source == 'fav':
            body['songs'] = None
        if category == 'different-ranking':
            body['songs'] = [{"music_id": "wrong-category"}]
        if failure and item_source == 'recommend':
            body = failure
        await route.fulfill(content_type='application/json', body=json.dumps(body))

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=LOCAL_CHROME_PATH, headless=True)
        try:
            page = await browser.new_page()
            await page.route('**/*', route_request)
            data = await read_music_list(page, source, limit)
            assert not audio_requests
            return data, requested
        finally:
            await browser.close()


def test_delayed_picker_reads_all_tabs_without_mixing_categories_or_audio():
    data, requested = asyncio.run(run_picker('all', limit=1))
    assert [(song['source'], song['music_id']) for song in data['items']] == [
        ('recommend', 'shared-song'), ('rank', 'shared-song'),
    ]
    assert requested == ['recommend', 'rank', 'rank', 'fav']
    assert data['items'][0]['duration'] == 23
    assert data['items'][0]['music_author'] == '测试作者'


@pytest.mark.parametrize('source', ['rank', 'fav'])
def test_open_picker_before_requesting_non_default_tab(source):
    data, requested = asyncio.run(run_picker(source))
    assert requested[0] == 'recommend'
    assert requested[-1] == source
    assert all(song['source'] == source for song in data['items'])
    if source == 'fav':
        assert data['items'] == []


@pytest.mark.parametrize('failure', [
    {"status_code": 8, "songs": []},
    {"status_code": 0, "songs": "invalid"},
])
def test_platform_error_is_not_reported_as_empty_success(failure):
    with pytest.raises(RuntimeError, match='接口返回异常|数据格式异常'):
        asyncio.run(run_picker('recommend', failure=failure))
