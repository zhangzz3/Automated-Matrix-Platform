import asyncio
from copy import deepcopy
from pathlib import Path
import time
from unittest.mock import AsyncMock

import pytest

from config.conf import LOCAL_CHROME_PATH
from fastapi_app.api.v1.account_warmup import router as task_router
from platforms.instagram import warmup
from utils.playwright_provider import async_playwright


@pytest.mark.asyncio
@pytest.mark.parametrize("keyword", ["黑发", "#黑发", " ＃黑发 "])
async def test_configured_instagram_warmup_search_and_actions(monkeypatch, keyword):
    if not LOCAL_CHROME_PATH or not Path(LOCAL_CHROME_PATH).is_file():
        pytest.skip("Local Chromium required")
    rules = deepcopy(task_router.DEFAULT_RULES)
    rules["copy_library"]["comment_templates"] = ["测试评论"]
    rules["copy_library"]["blocked_keywords"] = []
    stage = rules["rule_sets"]["instagram_1_3"]
    for action in ("like", "follow", "favorite", "comment"):
        stage["suggestions"][action] = True
        stage["probabilities"][action] = 1
    assert rules["rule_sets"]["tiktok_1_3"]["probabilities"]["like"] != 1

    counts = {}
    monkeypatch.setattr(task_router, "_record_status", lambda _: "cancelled" if counts.get("comment") == 2 else "running")
    monkeypatch.setattr(task_router, "_update_record_fields", lambda *args, **kwargs: None)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=LOCAL_CHROME_PATH, headless=True)
        try:
            context = await browser.new_context()
            await context.add_cookies([
                {"name": "sessionid", "value": "fixture", "url": "https://www.instagram.com/"},
                {"name": "ds_user_id", "value": "42", "url": "https://www.instagram.com/"},
            ])
            page = await context.new_page()
            requested_paths = []

            async def reply(route):
                url = route.request.url
                requested_paths.append(url)
                assert url.endswith("/explore/")
                html = """
                    <button onclick="document.querySelector('input').hidden=false"><svg width="20" height="20" aria-label="搜索"></svg></button>
                    <main>
                      <input hidden aria-label="搜索输入" oninput="results.hidden = this.value !== '#黑发'">
                      <section id="results" hidden>
                        <a href="/profile1/">账号</a>
                        <a href="/explore/tags/unrelated/">#旧搜索</a>
                        <a href="/explore/tags/%E9%BB%91%E5%8F%91/" onclick="openCollection(event)">#黑发</a>
                        <a href="/explore/tags/another/">#黑发晶</a>
                      </section>
                      <section id="collection" hidden>
                        <a href="/p/Photo/">照片</a>
                        <a href="/account/p/Video_1/" onclick="openVideo(event, 'Video_1')">
                          <svg role="img" aria-label="Reels" width="20" height="20"></svg>第一个视频
                        </a>
                        <a href="/reel/Video_2/" onclick="openVideo(event, 'Video_2')">第二个视频</a>
                        <button onclick="actions.push('outside-like')">赞</button>
                        <textarea placeholder="添加评论..."></textarea>
                      </section>
                    </main>
                    <template id="detail">
                      <div role="dialog" style="position:fixed;inset:0;display:flex;align-items:center;background:white">
                        <video width="300" height="180" autoplay muted playsinline></video>
                        <article>
                          <section>
                            <div role="button" onclick="this.querySelector('svg').setAttribute('aria-label','取消赞'); actions.push('like')">
                              <svg role="img" width="20" height="20" aria-label="赞"></svg>
                            </div>
                            <div role="button"><svg role="img" width="20" height="20" aria-label="评论"></svg></div>
                            <div role="button" onclick="if (event.target === this) actions.push('outer-favorite')">
                              <div role="button" onclick="this.querySelector('svg').setAttribute('aria-label','移除'); actions.push('favorite')">
                                <svg role="img" width="20" height="20" aria-label="收藏"></svg>
                              </div>
                            </div>
                          </section>
                          <div role="button" onclick="actions.push('like-comment')"><svg role="img" width="20" height="20" aria-label="赞"></svg></div>
                          <button onclick="this.textContent='已关注'; actions.push('follow')">关注</button>
                          <form onsubmit="event.preventDefault(); const field=this.querySelector('textarea');
                            document.querySelector('.posted').textContent=field.value; actions.push(field.value);
                            setTimeout(() => field.value='', 1500);">
                            <textarea placeholder="添加评论..."></textarea><button>发布</button>
                          </form>
                          <div class="posted"></div>
                        </article>
                      </div>
                    </template>
                    <script>
                    const actions = {push(value) {
                        const previous = JSON.parse(document.body.dataset.actions || '[]');
                        document.body.dataset.actions = JSON.stringify([...previous, value]);
                    }};
                    let frameTimer;
                    function openCollection(event) {
                        event.preventDefault();
                        const query = document.querySelector('input').value;
                        history.pushState(null, '', '/explore/search/keyword/?q=' + encodeURIComponent(query));
                        document.querySelector('input').hidden = true;
                        results.hidden = true;
                        collection.hidden = false;
                        actions.push(query);
                    }
                    function openVideo(event, code) {
                        event.preventDefault();
                        document.body.append(detail.content.cloneNode(true));
                        history.pushState(null, '', '/p/' + code + '/');
                        const video = document.querySelector('video');
                        const canvas = document.createElement('canvas');
                        const surface = canvas.getContext('2d');
                        video.srcObject = canvas.captureStream(15);
                        let frame = 0;
                        frameTimer = setInterval(() => {
                            surface.fillStyle = frame++ % 2 ? 'green' : 'blue';
                            surface.fillRect(0, 0, canvas.width, canvas.height);
                        }, 70);
                        actions.push(code);
                    }
                    document.addEventListener('keydown', event => {
                        if (event.key !== 'Escape') return;
                        clearInterval(frameTimer);
                        document.querySelector('[role=dialog]').remove();
                        history.replaceState(null, '', '/explore/search/keyword/?q=%23%E9%BB%91%E5%8F%91');
                    });
                    </script>
                """
                await route.fulfill(content_type="text/html; charset=utf-8", body=html)

            await context.route("**/*", reply)
            await task_router._execute_instagram_warmup(
                page=page, record_id="test", rules=rules, keyword_list=[keyword], keyword=keyword,
                deadline=time.monotonic() + 24, counts=counts, min_watch=1, max_watch=1,
                min_switch_swipes=2, max_switch_swipes=2, timing={"qualified_watch_seconds": 1}, user_id="42",
            )
            assert counts == {"view": 2, "like": 2, "favorite": 2, "follow": 2, "comment": 2}
            assert await page.evaluate("JSON.parse(document.body.dataset.actions)") == [
                "#黑发", "Video_1", "like", "favorite", "follow", "测试评论",
                "Video_2", "like", "favorite", "follow", "测试评论",
            ]
            assert requested_paths == ["https://www.instagram.com/explore/"]
            assert not await warmup.toggle_action(page.get_by_role("dialog"), "like", in_collection=True)
            assert not await warmup.toggle_action(page.get_by_role("dialog"), "favorite", in_collection=True)
        finally:
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_label", ["已关注", "关注"])
async def test_disappearing_instagram_follow_button_requires_profile_confirmation(profile_label):
    if not LOCAL_CHROME_PATH or not Path(LOCAL_CHROME_PATH).is_file():
        pytest.skip("Local Chromium required")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=LOCAL_CHROME_PATH, headless=True)
        try:
            context = await browser.new_context()
            page = await context.new_page()
            profile_reads = []

            async def serve_profile(route):
                profile_reads.append(route.request.url)
                await route.fulfill(
                    content_type="text/html; charset=utf-8",
                    body=f'<main><header><button aria-label="关注设置"><span>{profile_label}</span></button></header></main>',
                )

            await context.route("https://www.instagram.com/author/", serve_profile)
            await page.set_content("""
                <div role="dialog"><header>
                  <a href="https://www.instagram.com/author/">Author</a>
                  <a href="https://www.instagram.com/reels/audio/123/">Audio</a>
                  <button onclick="this.remove()">关注</button>
                </header></div>
            """)
            dialog = page.get_by_role("dialog")
            assert await warmup.toggle_action(dialog, "follow", in_collection=True) == (profile_label == "已关注")
            assert profile_reads == ["https://www.instagram.com/author/"]
            assert context.pages == [page]
            assert not await warmup.toggle_action(dialog, "follow", in_collection=True)
            assert len(profile_reads) == 1
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_missing_instagram_hashtag_does_not_switch_to_recommended_feed(monkeypatch):
    open_collection = AsyncMock(return_value="")
    navigate = AsyncMock()
    monkeypatch.setattr(warmup, "open_hashtag_collection", open_collection)
    monkeypatch.setattr(warmup, "navigate", navigate)
    monkeypatch.setattr(task_router, "_record_status", lambda _: "running")
    monkeypatch.setattr(task_router, "_update_record_fields", lambda *args, **kwargs: None)

    with pytest.raises(RuntimeError, match="话题合集"):
        await task_router._execute_instagram_warmup(
            page=None, record_id="test", rules=deepcopy(task_router.DEFAULT_RULES),
            keyword_list=["黑发", "护发"], keyword="黑发", deadline=time.monotonic() + 5,
            counts={}, min_watch=1, max_watch=1, min_switch_swipes=1, max_switch_swipes=1, timing={}, user_id="42",
        )

    assert [call.args[1] for call in open_collection.await_args_list] == ["#黑发", "#护发"]
    navigate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_method", ["close_window", "stop_button"])
async def test_instagram_stop_closes_browser_without_requeue(tmp_path, monkeypatch, stop_method):
    if not LOCAL_CHROME_PATH or not Path(LOCAL_CHROME_PATH).is_file():
        pytest.skip("Local Chromium required")

    cookie_file = tmp_path / "cookie.json"
    cookie_file.write_text('{"cookies":[],"origins":[]}', encoding="utf-8")
    account = {"account_id": "account", "user_id": "42", "platform": "instagram", "cookie_file": str(cookie_file)}
    record = {"id": "test", "account_id": "account", "platform": "instagram", "binding_id": "binding",
              "persona_id": "persona", "status": "queued", "planned_minutes": 1}
    store = {
        "records": [record], "bindings": [{"id": "binding", "platform": "instagram"}],
        "personas": [{"id": "persona", "rules": deepcopy(task_router.DEFAULT_RULES)}],
    }
    monkeypatch.setattr(task_router, "_load_store", lambda: store)
    monkeypatch.setattr(task_router, "_save_store", lambda _: None)
    monkeypatch.setattr(task_router, "_runtime_block_reason", lambda *args: "")
    monkeypatch.setattr(task_router, "_wait_for_warmup_browser_start_slot", AsyncMock())
    monkeypatch.setattr(task_router, "_notify_warmup_dispatcher", lambda: None)
    monkeypatch.setattr(task_router.cookie_manager, "get_account_by_id", lambda _: account)
    enqueue = AsyncMock()
    monkeypatch.setattr(task_router, "_enqueue_warmup_retry", enqueue)
    browsers = []
    ready = asyncio.Event()

    async def open_browser(playwright, **kwargs):
        browser = await playwright.chromium.launch(executable_path=LOCAL_CHROME_PATH, headless=True)
        browsers.append(browser)
        context = await browser.new_context()
        return browser, context, None, {"mode": "unbound_default"}, "Chromium"

    async def run_browser(*, page, **kwargs):
        await page.set_content("<main>Instagram</main>")
        ready.set()
        if stop_method == "close_window":
            await page.close()
        await page.locator("video").wait_for(timeout=10000)

    monkeypatch.setattr(task_router, "_create_warmup_browser_context", open_browser)
    monkeypatch.setattr(task_router, "_execute_instagram_warmup", run_browser)
    job = asyncio.create_task(task_router._run_warmup_queue_item("test"))
    monkeypatch.setattr(task_router, "_RUNNING_RECORDS", {"test": job})
    monkeypatch.setattr(task_router, "_WARMUP_ACTIVE_IDS", {"test"})
    try:
        await asyncio.wait_for(ready.wait(), timeout=15)
        if stop_method == "stop_button":
            response = await task_router.cancel_record("test")
            assert response["data"]["status"] == "cancelled"
            with pytest.raises(asyncio.CancelledError):
                await job
        else:
            await job
            assert "窗口已关闭" in record["content_note"]
        assert record["status"] == "cancelled"
        assert not task_router._WARMUP_ACTIVE_IDS
        assert browsers and not browsers[0].is_connected()
        enqueue.assert_not_called()
    finally:
        if not job.done():
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
