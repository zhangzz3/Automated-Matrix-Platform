import asyncio
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi_app.services.douyin_search_outreach_service import DouyinSearchOutreachService


class DouyinSearchOutreachServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.service = DouyinSearchOutreachService(Path(self.temp_dir.name) / "search_outreach.db")
        self.account = {
            "account_id": "douyin-account-1",
            "platform": "douyin",
            "cookie_file": "douyin-account-1.json",
        }
        self.service._account = lambda account_id: dict(self.account)  # type: ignore[method-assign]

    def tearDown(self):
        self.temp_dir.cleanup()

    def _task(self, **overrides):
        payload = {
            "name": "关键词搜索引流",
            "account_id": "douyin-account-1",
            "keywords": ["育儿", "儿童营养", "亲子互动"],
            "comment_templates": ["感谢分享，内容很实用。", "这个思路不错，值得参考。"],
            "max_videos_per_keyword": 3,
            "send_count_per_run": 2,
            "daily_send_limit": 5,
        }
        payload.update(overrides)
        return self.service.create_task(**payload)

    def test_create_task_persists_independent_configuration(self):
        task = self._task()

        stored = self.service.get_task(task["id"])

        self.assertEqual(stored["status"], "ready")
        self.assertEqual(stored["keywords"], ["育儿", "儿童营养", "亲子互动"])
        self.assertEqual(stored["send_count_per_run"], 2)
        self.assertEqual(stored["daily_remaining"], 5)
        with closing(self.service._connect()) as conn:
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        self.assertIn("douyin_search_outreach_tasks", names)
        self.assertNotIn("douyin_traffic_tasks", names)

    def test_create_task_persists_image_aware_comment_template(self):
        image_path = Path(self.temp_dir.name) / "comment.png"
        image_path.write_bytes(b"png-test")

        task = self._task(
            comment_templates=[
                {"text": "图文评论", "image_paths": [str(image_path)]},
                "纯文字评论",
            ]
        )

        stored = self.service.get_task(task["id"])

        self.assertEqual(stored["comment_templates"], ["图文评论", "纯文字评论"])
        self.assertEqual(stored["comment_template_items"][0]["image_paths"], [str(image_path.resolve())])
        self.assertEqual(stored["comment_template_items"][1]["image_paths"], [])

    def test_create_task_rejects_per_run_above_daily_limit(self):
        with self.assertRaisesRegex(ValueError, "不能超过每日发送上限"):
            self._task(send_count_per_run=4, daily_send_limit=3)

    def test_choose_candidates_spreads_first_round_across_keywords(self):
        candidates = [
            {"aweme_id": "101", "keyword": "育儿"},
            {"aweme_id": "102", "keyword": "育儿"},
            {"aweme_id": "201", "keyword": "营养"},
            {"aweme_id": "301", "keyword": "亲子"},
        ]

        with patch("fastapi_app.services.douyin_search_outreach_service.random.shuffle", side_effect=lambda items: None):
            selected = self.service._choose_candidates(candidates, 3)

        self.assertEqual(len(selected), 3)
        self.assertEqual({item["keyword"] for item in selected}, {"育儿", "营养", "亲子"})

    async def test_collect_candidates_browses_each_keyword_before_switching(self):
        task = self._task(max_videos_per_keyword=2)
        with patch.object(self.service, "_has_active_warmup", return_value=False):
            _, run_id = self.service._prepare_run(task["id"])

        cards = {
            "育儿": [{"aweme_id": "101", "video_url": "https://www.douyin.com/video/101"}],
            "儿童营养": [{"aweme_id": "201", "video_url": "https://www.douyin.com/video/201"}],
            "亲子互动": [{"aweme_id": "301", "video_url": "https://www.douyin.com/video/301"}],
        }

        async def collect_cards(_page, keyword):
            return cards[keyword]

        browse_mock = AsyncMock(return_value=1)
        with (
            patch("fastapi_app.api.v1.account_warmup.router._search_douyin_keyword", new=AsyncMock(return_value=True)),
            patch("fastapi_app.api.v1.account_warmup.router._wait_for_douyin_search_videos_loaded", new=AsyncMock(return_value=True)),
            patch("fastapi_app.api.v1.account_warmup.router._nudge_search_results", new=AsyncMock()),
            patch("fastapi_app.api.v1.account_warmup.router._human_delay", new=AsyncMock()),
            patch("fastapi_app.services.douyin_search_outreach_service.random.shuffle", side_effect=lambda items: None),
            patch("fastapi_app.services.douyin_search_outreach_service.random.randint", return_value=2),
            patch.object(self.service, "_collect_search_cards", new=AsyncMock(side_effect=collect_cards)),
            patch.object(self.service, "_browse_keyword_videos", new=browse_mock),
        ):
            candidates = await self.service._collect_candidates(object(), task, run_id)

        self.assertEqual({item["aweme_id"] for item in candidates}, {"101", "201", "301"})
        self.assertEqual(browse_mock.await_count, 3)
        self.assertEqual(
            {call.args[1] for call in browse_mock.await_args_list},
            {"育儿", "儿童营养", "亲子互动"},
        )

    async def test_collect_candidates_comments_selected_video_before_next_keyword_search(self):
        task = self._task(send_count_per_run=2, max_videos_per_keyword=2)
        with patch.object(self.service, "_has_active_warmup", return_value=False):
            _, run_id = self.service._prepare_run(task["id"])

        cards = {
            "育儿": [
                {"aweme_id": "101", "video_url": "https://www.douyin.com/video/101"},
                {"aweme_id": "102", "video_url": "https://www.douyin.com/video/102"},
            ],
            "儿童营养": [
                {"aweme_id": "201", "video_url": "https://www.douyin.com/video/201"},
                {"aweme_id": "202", "video_url": "https://www.douyin.com/video/202"},
            ],
            "亲子互动": [
                {"aweme_id": "301", "video_url": "https://www.douyin.com/video/301"},
                {"aweme_id": "302", "video_url": "https://www.douyin.com/video/302"},
            ],
        }
        events = []

        async def search(_page, keyword, **_kwargs):
            events.append(f"search:{keyword}")
            return True

        async def collect_cards(_page, keyword):
            return cards[keyword]

        async def send_selected(_page, video):
            events.append(f"comment:{video['aweme_id']}")
            return {"sent": True}

        async def browse(_page, keyword, candidates, _run_id, **kwargs):
            selected_ids = kwargs["selected_aweme_ids"]
            events.append(f"browse:{keyword}")
            for candidate in candidates:
                if candidate["aweme_id"] in selected_ids:
                    await kwargs["selected_callback"](_page, candidate)
            return len(candidates)

        with (
            patch("fastapi_app.api.v1.account_warmup.router._search_douyin_keyword", new=AsyncMock(side_effect=search)),
            patch("fastapi_app.api.v1.account_warmup.router._wait_for_douyin_search_videos_loaded", new=AsyncMock(return_value=True)),
            patch("fastapi_app.api.v1.account_warmup.router._nudge_search_results", new=AsyncMock()),
            patch("fastapi_app.api.v1.account_warmup.router._human_delay", new=AsyncMock()),
            patch("fastapi_app.services.douyin_search_outreach_service.random.shuffle", side_effect=lambda items: None),
            patch("fastapi_app.services.douyin_search_outreach_service.random.randint", return_value=2),
            patch.object(self.service, "_collect_search_cards", new=AsyncMock(side_effect=collect_cards)),
            patch.object(self.service, "_browse_keyword_videos", new=AsyncMock(side_effect=browse)),
        ):
            candidates = await self.service._collect_candidates(
                object(),
                task,
                run_id,
                requested_count=2,
                selected_callback=send_selected,
            )

        self.assertEqual(len(candidates), 6)
        comment_events = [event for event in events if event.startswith("comment:")]
        self.assertEqual(len(comment_events), 2)
        self.assertTrue(any(event in {"comment:101", "comment:102"} for event in comment_events))
        self.assertTrue(any(event in {"comment:201", "comment:202"} for event in comment_events))
        first_keyword_comment = next(event for event in comment_events if event in {"comment:101", "comment:102"})
        second_keyword_comment = next(event for event in comment_events if event in {"comment:201", "comment:202"})
        self.assertLess(events.index(first_keyword_comment), events.index("search:儿童营养"))
        self.assertLess(events.index(second_keyword_comment), events.index("search:亲子互动"))

    async def test_browse_keyword_videos_opens_watches_and_returns_for_each_video(self):
        page = type("Page", (), {"mouse": AsyncMock()})()
        candidates = [
            {"aweme_id": "101", "video_url": "https://www.douyin.com/video/101"},
            {"aweme_id": "102", "video_url": "https://www.douyin.com/video/102"},
            {"aweme_id": "103", "video_url": "https://www.douyin.com/video/103"},
            {"aweme_id": "104", "video_url": "https://www.douyin.com/video/104"},
        ]
        open_mock = AsyncMock(return_value=True)
        return_mock = AsyncMock()
        with (
            patch("fastapi_app.api.v1.account_warmup.router._human_delay", new=AsyncMock()),
            patch("fastapi_app.api.v1.account_warmup.router._watch_with_natural_motion", new=AsyncMock()) as watch_mock,
            patch("fastapi_app.services.douyin_search_outreach_service.random.shuffle", side_effect=lambda items: None),
            patch("fastapi_app.services.douyin_search_outreach_service.random.randint", return_value=2),
            patch.object(self.service, "_open_search_candidate_video", new=open_mock),
            patch.object(self.service, "_return_to_keyword_search", new=return_mock),
        ):
            viewed = await self.service._browse_keyword_videos(page, "育儿", candidates, run_id=1)

        self.assertEqual(viewed, 4)
        self.assertEqual(open_mock.await_count, 4)
        self.assertEqual(watch_mock.await_count, 4)
        self.assertEqual(return_mock.await_count, 4)

    async def test_browse_keyword_videos_comments_selected_video_before_returning(self):
        page = type("Page", (), {"mouse": AsyncMock()})()
        candidates = [
            {"aweme_id": "101", "video_url": "https://www.douyin.com/video/101"},
            {"aweme_id": "102", "video_url": "https://www.douyin.com/video/102"},
        ]
        events = []

        async def open_video(_page, video, **_kwargs):
            events.append(f"open:{video['aweme_id']}")
            return True

        async def send_comment(_page, video):
            events.append(f"comment:{video['aweme_id']}")
            return {"sent": True}

        async def return_search(_page, keyword, _run_id):
            events.append(f"return:{keyword}")

        with (
            patch("fastapi_app.api.v1.account_warmup.router._human_delay", new=AsyncMock()),
            patch("fastapi_app.api.v1.account_warmup.router._watch_with_natural_motion", new=AsyncMock()),
            patch("fastapi_app.services.douyin_search_outreach_service.random.shuffle", side_effect=lambda items: None),
            patch("fastapi_app.services.douyin_search_outreach_service.random.randint", return_value=2),
            patch.object(self.service, "_open_search_candidate_video", new=AsyncMock(side_effect=open_video)),
            patch.object(self.service, "_return_to_keyword_search", new=AsyncMock(side_effect=return_search)),
        ):
            viewed = await self.service._browse_keyword_videos(
                page,
                "育儿",
                candidates,
                run_id=1,
                selected_aweme_ids={"102"},
                selected_callback=send_comment,
            )

        self.assertEqual(viewed, 2)
        self.assertEqual(events, ["open:101", "return:育儿", "open:102", "comment:102", "return:育儿"])
        page.mouse.wheel.assert_not_awaited()

    async def test_return_to_keyword_closes_search_modal_without_researching(self):
        class FakePage:
            url = "https://www.douyin.com/search/育儿?aid=test&modal_id=1001&type=video"

        with (
            patch("fastapi_app.api.v1.account_warmup.router._is_douyin_video_page", new=AsyncMock(return_value=True)),
            patch("fastapi_app.api.v1.account_warmup.router._close_douyin_search_video_modal", new=AsyncMock(return_value=True)) as close_mock,
            patch("fastapi_app.api.v1.account_warmup.router._wait_for_douyin_search_videos_loaded", new=AsyncMock(return_value=True)),
        ):
            await self.service._return_to_keyword_search(FakePage(), "育儿", run_id=1)

        close_mock.assert_awaited_once()

    async def test_close_search_video_modal_clicks_close_point_and_waits_for_search_url(self):
        from fastapi_app.api.v1.account_warmup import router

        class FakeMouse:
            def __init__(self, page):
                self.page = page
                self.clicks = []

            async def click(self, x, y):
                self.clicks.append((x, y))
                self.page.url = "https://www.douyin.com/search/育儿?aid=test&type=video"

        class FakePage:
            url = "https://www.douyin.com/search/育儿?aid=test&modal_id=1001&type=video"
            viewport_size = {"width": 1920, "height": 945}

            def __init__(self):
                self.mouse = FakeMouse(self)

            async def evaluate(self, _script):
                return {"x": 84, "y": 69}

            async def wait_for_timeout(self, _milliseconds):
                return None

            class _Keyboard:
                async def press(self, _key):
                    raise AssertionError("关闭按钮点击成功后不应使用 Escape")

            keyboard = _Keyboard()

        page = FakePage()

        closed = await router._close_douyin_search_video_modal(page)

        self.assertTrue(closed)
        self.assertEqual(page.mouse.clicks, [(84.0, 69.0)])

    async def test_open_comment_panel_clicks_bottom_interaction_row_before_fallback(self):
        from fastapi_app.api.v1.account_warmup import router

        class FakeMouse:
            def __init__(self, page):
                self.page = page
                self.clicks = []

            async def click(self, x, y):
                self.clicks.append((x, y))
                self.page.clicked = True

        class FakePage:
            viewport_size = {"width": 1920, "height": 1000}
            url = "https://www.douyin.com/video/1001"

            def __init__(self):
                self.clicked = False
                self.mouse = FakeMouse(self)

            async def evaluate(self, script, arg=None):
                if "rowCount" in script:
                    return {"xRatio": 0.145, "yRatio": 0.93, "rowCount": 4}
                if "const editor = Array.from" in script:
                    return self.clicked
                raise AssertionError(f"unexpected page.evaluate script: {script[:80]}")

            async def wait_for_timeout(self, _milliseconds):
                return None

            def locator(self, _selector):
                raise AssertionError("generic selector fallback should not run")

        page = FakePage()

        with patch.object(router, "_human_delay", new=AsyncMock()):
            opened = await router._open_comment_panel(page, record_id="test-bottom-row")

        self.assertTrue(opened)
        self.assertEqual(page.mouse.clicks, [(278, 930)])

    async def test_send_selected_video_comments_current_search_modal_without_researching(self):
        task = self._task(send_count_per_run=1)
        with patch.object(self.service, "_has_active_warmup", return_value=False):
            _, run_id = self.service._prepare_run(task["id"])
        video = {
            "aweme_id": "1001",
            "video_url": "https://www.douyin.com/video/1001",
            "keyword": "育儿",
        }
        result_id = self.service._create_result(run_id, task, video, "测试引流评论")

        class FakePage:
            url = "https://www.douyin.com/video/1001"

        with (
            patch("fastapi_app.api.v1.account_warmup.router._human_delay", new=AsyncMock()),
            patch("fastapi_app.api.v1.account_warmup.router._douyin_comment_verification_required", new=AsyncMock(return_value=False)),
            patch("fastapi_app.api.v1.account_warmup.router._current_douyin_aweme_id", new=AsyncMock(return_value="1001")),
            patch("fastapi_app.api.v1.account_warmup.router._open_comment_panel", new=AsyncMock(return_value=True)),
            patch("fastapi_app.api.v1.account_warmup.router._send_comment_in_panel", new=AsyncMock(return_value={"record": {"cid": "cid-1", "id": 9}})),
            patch("fastapi_app.api.v1.account_warmup.router._search_douyin_keyword", new=AsyncMock()) as search_mock,
        ):
            outcome = await self.service._send_selected_video(
                FakePage(),
                run_id=run_id,
                result_id=result_id,
                task=task,
                video=video,
                comment_text="测试引流评论",
            )

        self.assertEqual(outcome, {"sent": True, "cid": "cid-1"})
        search_mock.assert_not_awaited()

    async def test_send_selected_video_rejects_modal_for_another_video_before_comment(self):
        task = self._task(send_count_per_run=1)
        with patch.object(self.service, "_has_active_warmup", return_value=False):
            _, run_id = self.service._prepare_run(task["id"])
        video = {
            "aweme_id": "1001",
            "video_url": "https://www.douyin.com/video/1001",
            "keyword": "育儿",
        }
        result_id = self.service._create_result(run_id, task, video, "测试引流评论")

        class FakePage:
            url = "https://www.douyin.com/search/育儿?aid=test&modal_id=9999&type=video"

        open_comment = AsyncMock(return_value=True)
        send_comment = AsyncMock(return_value={"record": {"cid": "cid-1", "id": 9}})
        with (
            patch("fastapi_app.api.v1.account_warmup.router._human_delay", new=AsyncMock()),
            patch("fastapi_app.api.v1.account_warmup.router._current_douyin_aweme_id", new=AsyncMock(return_value="9999")),
            patch("fastapi_app.api.v1.account_warmup.router._open_comment_panel", new=open_comment),
            patch("fastapi_app.api.v1.account_warmup.router._send_comment_in_panel", new=send_comment),
            patch.object(self.service, "_restore_selected_video", new=AsyncMock(return_value=False)) as restore_mock,
        ):
            outcome = await self.service._send_selected_video(
                FakePage(),
                run_id=run_id,
                result_id=result_id,
                task=task,
                video=video,
                comment_text="测试引流评论",
            )

        self.assertFalse(outcome["sent"])
        self.assertIn("不一致", outcome["error"])
        restore_mock.assert_awaited_once()
        open_comment.assert_not_awaited()
        send_comment.assert_not_awaited()
        self.assertEqual(self.service.list_results(run_id)["items"][0]["status"], "failed")

    async def test_send_selected_video_comments_without_pausing_playback(self):
        task = self._task(send_count_per_run=1)
        with patch.object(self.service, "_has_active_warmup", return_value=False):
            _, run_id = self.service._prepare_run(task["id"])
        video = {
            "aweme_id": "1001",
            "video_url": "https://www.douyin.com/video/1001",
            "keyword": "育儿",
        }
        result_id = self.service._create_result(run_id, task, video, "测试引流评论")
        events = []

        class FakePage:
            url = "https://www.douyin.com/video/1001"

            async def evaluate(self, script, *args):
                if "setInterval(apply" in script:
                    events.append("lock")
                elif "delete window[KEY]" in script:
                    events.append("unlock")
                return False

        async def send_comment(*_args, **_kwargs):
            events.append("send")
            return {"record": {"cid": "cid-1", "id": 9}}

        with (
            patch("fastapi_app.api.v1.account_warmup.router._human_delay", new=AsyncMock()),
            patch("fastapi_app.api.v1.account_warmup.router._douyin_comment_verification_required", new=AsyncMock(return_value=False)),
            patch("fastapi_app.api.v1.account_warmup.router._current_douyin_aweme_id", new=AsyncMock(return_value="1001")),
            patch("fastapi_app.api.v1.account_warmup.router._open_comment_panel", new=AsyncMock(return_value=True)),
            patch("fastapi_app.api.v1.account_warmup.router._send_comment_in_panel", new=send_comment),
        ):
            outcome = await self.service._send_selected_video(
                FakePage(),
                run_id=run_id,
                result_id=result_id,
                task=task,
                video=video,
                comment_text="测试引流评论",
            )

        self.assertTrue(outcome["sent"])
        self.assertEqual(events, ["send"])

    async def test_browse_keyword_videos_comments_image_post_without_locking(self):
        events = []

        class FakePage:
            url = ""

            def __init__(self):
                self.mouse = AsyncMock()

            async def evaluate(self, script, *args):
                # Image-post probe returns True; the video lock is never used.
                return "inDetail" in script

        page = FakePage()
        candidates = [{"aweme_id": "101", "video_url": "https://www.douyin.com/video/101"}]

        async def open_video(_page, video, **_kwargs):
            events.append(f"open:{video['aweme_id']}")
            return True

        async def send_comment(_page, video):
            events.append(f"comment:{video['aweme_id']}")
            return {"sent": True}

        async def return_search(_page, keyword, _run_id):
            events.append(f"return:{keyword}")

        with (
            patch("fastapi_app.api.v1.account_warmup.router._human_delay", new=AsyncMock()),
            patch("fastapi_app.api.v1.account_warmup.router._watch_with_natural_motion", new=AsyncMock()) as watch_mock,
            patch("fastapi_app.services.douyin_search_outreach_service.random.shuffle", side_effect=lambda items: None),
            patch.object(self.service, "_open_search_candidate_video", new=AsyncMock(side_effect=open_video)),
            patch.object(self.service, "_return_to_keyword_search", new=AsyncMock(side_effect=return_search)),
        ):
            viewed = await self.service._browse_keyword_videos(
                page,
                "育儿",
                candidates,
                run_id=1,
                selected_aweme_ids={"101"},
                selected_callback=send_comment,
            )

        self.assertEqual(viewed, 1)
        self.assertEqual(events, ["open:101", "comment:101", "return:育儿"])
        watch_mock.assert_not_awaited()

    async def test_normalize_candidates_keeps_image_posts(self):
        candidates = DouyinSearchOutreachService._normalize_candidates(
            [
                {"aweme_id": "101", "title": "00:00 349 首先我妈NB #孕前孕后对比"},
                {"aweme_id": "102", "title": "00:31 3.2万 250~135 减肥逆袭"},
            ],
            "减肥",
        )

        self.assertEqual([candidate["aweme_id"] for candidate in candidates], ["101", "102"])

    async def test_autoplay_next_is_switched_off_when_active(self):
        from fastapi_app.services.douyin_search_outreach_service import (
            _ensure_douyin_autoplay_off,
        )

        class FakeMouse:
            def __init__(self, page):
                self.page = page
                self.clicks = []

            async def click(self, x, y):
                self.clicks.append((x, y))
                self.page.active = False

        class FakePage:
            def __init__(self):
                self.active = True
                self.mouse = FakeMouse(self)

            async def evaluate(self, script, *args):
                return {"found": True, "active": self.active, "x": 100, "y": 200}

        page = FakePage()
        result = await _ensure_douyin_autoplay_off(page)

        self.assertTrue(result)
        self.assertEqual(page.mouse.clicks, [(100.0, 200.0)])

    async def test_browse_keyword_videos_comments_selected_video_without_pausing(self):
        events = []

        class FakePage:
            url = ""

            def __init__(self):
                self.mouse = AsyncMock()

            async def evaluate(self, script, *args):
                if "inDetail" in script:
                    return False
                return False

        page = FakePage()
        candidates = [
            {"aweme_id": "101", "video_url": "https://www.douyin.com/video/101"},
            {"aweme_id": "102", "video_url": "https://www.douyin.com/video/102"},
        ]

        async def open_video(_page, video, **_kwargs):
            events.append(f"open:{video['aweme_id']}")
            return True

        async def send_comment(_page, video):
            events.append(f"comment:{video['aweme_id']}")
            return {"sent": True}

        async def return_search(_page, keyword, _run_id):
            events.append(f"return:{keyword}")

        with (
            patch("fastapi_app.api.v1.account_warmup.router._human_delay", new=AsyncMock()),
            patch("fastapi_app.api.v1.account_warmup.router._watch_with_natural_motion", new=AsyncMock()),
            patch("fastapi_app.services.douyin_search_outreach_service.random.shuffle", side_effect=lambda items: None),
            patch("fastapi_app.services.douyin_search_outreach_service.random.randint", return_value=2),
            patch.object(self.service, "_open_search_candidate_video", new=AsyncMock(side_effect=open_video)),
            patch.object(self.service, "_return_to_keyword_search", new=AsyncMock(side_effect=return_search)),
        ):
            viewed = await self.service._browse_keyword_videos(
                page,
                "育儿",
                candidates,
                run_id=1,
                selected_aweme_ids={"102"},
                selected_callback=send_comment,
            )

        self.assertEqual(viewed, 2)
        self.assertEqual(
            events,
            ["open:101", "return:育儿", "open:102", "comment:102", "return:育儿"],
        )

    async def test_pre_send_gate_rejects_video_that_switched_while_typing(self):
        from fastapi_app.api.v1.account_warmup.router import _verify_target_video_before_send

        class FakePage:
            async def evaluate(self, script, *args):
                return True

        with patch(
            "fastapi_app.api.v1.account_warmup.router._current_douyin_aweme_id",
            new=AsyncMock(return_value="9999"),
        ):
            error = await _verify_target_video_before_send(FakePage(), "1001", "rec-1")

        self.assertIn("点击发送前目标视频已切换", error)
        self.assertIn("1001", error)
        self.assertIn("9999", error)

    async def test_pre_send_gate_does_not_pause_playback(self):
        from fastapi_app.api.v1.account_warmup.router import _verify_target_video_before_send

        class FakePage:
            def __init__(self):
                self.calls = 0

            async def evaluate(self, script, *args):
                self.calls += 1
                return True

        page = FakePage()
        with patch(
            "fastapi_app.api.v1.account_warmup.router._current_douyin_aweme_id",
            new=AsyncMock(return_value="1001"),
        ):
            error = await _verify_target_video_before_send(page, "1001", "rec-1")

        self.assertIsNone(error)
        self.assertEqual(page.calls, 0)

    async def test_restore_selected_video_reopens_original_search_candidate_after_modal_switch(self):
        video = {
            "aweme_id": "1001",
            "video_url": "https://www.douyin.com/video/1001",
            "keyword": "育儿",
        }

        class FakePage:
            url = "https://www.douyin.com/search/育儿?type=video&modal_id=9999"

        page = FakePage()
        with (
            patch("fastapi_app.api.v1.account_warmup.router._current_douyin_aweme_id", new=AsyncMock(side_effect=["9999", "1001"])),
            patch.object(self.service, "_return_to_keyword_search", new=AsyncMock()) as return_mock,
            patch.object(self.service, "_open_search_candidate_video", new=AsyncMock(return_value=True)) as open_mock,
        ):
            restored = await self.service._restore_selected_video(page, video, run_id=1)

        self.assertTrue(restored)
        return_mock.assert_awaited_once_with(page, "育儿", 1)
        open_mock.assert_awaited_once_with(page, video, fallback_offset=0)

    async def test_unbound_account_uses_local_network_without_proxy(self):
        self.account["cookie"] = {"cookies": []}
        context_factory = AsyncMock(return_value=(object(), object(), {"device_id": "device-1"}, {}))
        playwright_manager = AsyncMock()
        playwright_manager.start.return_value = object()

        with (
            patch(
                "fastapi_app.api.v1.account_warmup.router._resolve_warmup_network",
                return_value={
                    "mode": "unbound_default",
                    "ip_id": "",
                    "proxy": None,
                    "description": "账号未绑定代理，使用本机直连",
                },
            ),
            patch("fastapi_app.api.v1.account_warmup.router._build_warmup_launch_kwargs", return_value={}),
            patch(
                "fastapi_app.api.v1.account_warmup.router._verify_warmup_browser_outbound_ip",
                new=AsyncMock(return_value=""),
            ),
            patch("fastapi_app.services.douyin_search_outreach_service.async_playwright", return_value=playwright_manager),
            patch(
                "fastapi_app.services.douyin_search_outreach_service.create_context_with_policy",
                new=context_factory,
            ),
        ):
            await self.service._open_warmup_browser(self.account, run_id=1)

        kwargs = context_factory.await_args.kwargs
        self.assertTrue(kwargs["disable_proxy"])
        self.assertNotIn("proxy", kwargs["launch_kwargs"])

    async def test_start_task_creates_background_run_without_waiting_for_execution(self):
        task = self._task()
        gate = asyncio.Event()

        async def fake_execute(task_id, run_id):
            await gate.wait()
            self.service._update_run(run_id, status="completed", finished_at="2026-08-28T12:00:00+08:00")
            self.service._set_task_status(task_id, "ready", last_run_id=run_id)
            return {"task": self.service.get_task(task_id), "run": self.service.get_run(run_id), "results": {"items": []}}

        with (
            patch.object(self.service, "_has_active_warmup", return_value=False),
            patch.object(self.service, "_execute_run", new=AsyncMock(side_effect=fake_execute)),
        ):
            started = await self.service.start_task(task["id"])
            self.assertEqual(started["run"]["status"], "queued")
            self.assertEqual(self.service.get_task(task["id"])["status"], "queued")
            gate.set()
            await asyncio.sleep(0)

    async def test_stop_run_marks_queued_run_cancelled(self):
        task = self._task()
        with patch.object(self.service, "_has_active_warmup", return_value=False):
            _, run_id = self.service._prepare_run(task["id"])

        background_task = asyncio.create_task(asyncio.sleep(60))
        self.service._running_tasks[run_id] = background_task
        stopped = await self.service.stop_run(run_id)

        self.assertEqual(stopped["status"], "cancelled")
        self.assertEqual(self.service.get_task(task["id"])["status"], "ready")
        self.assertNotIn(run_id, self.service._running_tasks)
        self.assertTrue(background_task.cancelled() or background_task.cancelling())

    def test_delete_task_rejects_queued_run(self):
        task = self._task()
        with patch.object(self.service, "_has_active_warmup", return_value=False):
            self.service._prepare_run(task["id"])

        with self.assertRaisesRegex(ValueError, "任务正在运行"):
            self.service.delete_task(task["id"])

    def test_list_results_rejects_unknown_run(self):
        with self.assertRaisesRegex(ValueError, "运行记录不存在"):
            self.service.list_results(999999)

    async def test_execute_run_stops_after_first_failed_comment(self):
        task = self._task(send_count_per_run=2)
        with patch.object(self.service, "_has_active_warmup", return_value=False):
            _, run_id = self.service._prepare_run(task["id"])

        class _Context:
            async def new_page(self):
                return object()

            async def close(self):
                return None

        class _Browser:
            async def close(self):
                return None

        class _Playwright:
            async def stop(self):
                return None

        candidates = [
            {"aweme_id": "1001", "video_url": "https://www.douyin.com/video/1001", "keyword": "育儿"},
            {"aweme_id": "1002", "video_url": "https://www.douyin.com/video/1002", "keyword": "营养"},
        ]

        async def collect_candidates(page, _task, _run_id, **kwargs):
            await kwargs["selected_callback"](page, candidates[0])
            return candidates

        with (
            patch.object(self.service, "_open_warmup_browser", new=AsyncMock(return_value=(_Playwright(), _Browser(), _Context(), {}, "1.2.3.4"))),
            patch.object(self.service, "_collect_candidates", new=AsyncMock(side_effect=collect_candidates)),
            patch.object(self.service, "_daily_sent_count", return_value=0),
            patch.object(self.service, "_send_selected_video", new=AsyncMock(return_value={"sent": False, "error": "评论面板不可用", "screenshot": "C:/tmp/error.png"})) as send_mock,
        ):
            result = await self.service._execute_run(task["id"], run_id)

        self.assertEqual(result["run"]["status"], "failed")
        self.assertEqual(result["run"]["failed_count"], 1)
        self.assertEqual(send_mock.await_count, 1)
        self.assertEqual(result["results"]["total"], 1)
        self.assertEqual(result["results"]["items"][0]["status"], "pending")

    async def test_execute_run_stops_after_published_unconfirmed_without_counting_failure(self):
        task = self._task(send_count_per_run=2)
        with patch.object(self.service, "_has_active_warmup", return_value=False):
            _, run_id = self.service._prepare_run(task["id"])

        class _Context:
            async def new_page(self):
                return object()

            async def close(self):
                return None

        class _Browser:
            async def close(self):
                return None

        class _Playwright:
            async def stop(self):
                return None

        candidates = [
            {"aweme_id": "1001", "video_url": "https://www.douyin.com/video/1001", "keyword": "育儿"},
            {"aweme_id": "1002", "video_url": "https://www.douyin.com/video/1002", "keyword": "营养"},
        ]

        async def collect_candidates(page, _task, _run_id, **kwargs):
            await kwargs["selected_callback"](page, candidates[0])
            return candidates

        async def unconfirmed_send(*_args, result_id, **_kwargs):
            self.service._update_result(result_id, status="published_unconfirmed", last_error="页面显示已发布，但缺 CID")
            return {"sent": False, "publish_unconfirmed": True, "error": "页面显示已发布，但缺 CID", "screenshot": "C:/tmp/unconfirmed.png"}

        with (
            patch.object(
                self.service,
                "_open_warmup_browser",
                new=AsyncMock(return_value=(_Playwright(), _Browser(), _Context(), {}, "1.2.3.4")),
            ),
            patch.object(self.service, "_collect_candidates", new=AsyncMock(side_effect=collect_candidates)),
            patch.object(self.service, "_daily_sent_count", return_value=0),
            patch.object(self.service, "_send_selected_video", new=AsyncMock(side_effect=unconfirmed_send)) as send_mock,
        ):
            result = await self.service._execute_run(task["id"], run_id)

        self.assertEqual(result["run"]["status"], "completed")
        self.assertEqual(result["run"]["sent_count"], 0)
        self.assertEqual(result["run"]["unconfirmed_count"], 1)
        self.assertEqual(result["run"]["failed_count"], 0)
        self.assertEqual(send_mock.await_count, 1)
        self.assertEqual(result["results"]["items"][0]["status"], "published_unconfirmed")

    async def test_stop_during_completed_send_keeps_cancelled_status_and_sent_count(self):
        task = self._task(send_count_per_run=1)
        with patch.object(self.service, "_has_active_warmup", return_value=False):
            _, run_id = self.service._prepare_run(task["id"])

        class _Context:
            async def new_page(self):
                return object()

            async def close(self):
                return None

        class _Browser:
            async def close(self):
                return None

        class _Playwright:
            async def stop(self):
                return None

        send_started = asyncio.Event()
        never_finishes = asyncio.Event()

        async def fake_send(*args, result_id, **kwargs):
            self.service._update_result(result_id, status="sent", cid="cid-1", sent_at="2026-08-28T12:00:00+08:00")
            send_started.set()
            await never_finishes.wait()
            return {"sent": True, "cid": "cid-1"}

        candidates = [{"aweme_id": "1001", "video_url": "https://www.douyin.com/video/1001", "keyword": "育儿"}]

        async def collect_candidates(page, _task, _run_id, **kwargs):
            await kwargs["selected_callback"](page, candidates[0])
            return candidates

        with (
            patch.object(self.service, "_open_warmup_browser", new=AsyncMock(return_value=(_Playwright(), _Browser(), _Context(), {}, "1.2.3.4"))),
            patch.object(self.service, "_collect_candidates", new=AsyncMock(side_effect=collect_candidates)),
            patch.object(self.service, "_daily_sent_count", return_value=0),
            patch.object(self.service, "_send_selected_video", new=AsyncMock(side_effect=fake_send)),
        ):
            execution = asyncio.create_task(self.service._execute_run(task["id"], run_id))
            self.service._running_tasks[run_id] = execution
            await send_started.wait()
            await self.service.stop_run(run_id)
            with self.assertRaises(asyncio.CancelledError):
                await execution

        run = self.service.get_run(run_id)
        self.assertEqual(run["status"], "cancelled")
        self.assertEqual(run["sent_count"], 1)
        self.assertEqual(run["failed_count"], 0)


if __name__ == "__main__":
    unittest.main()
