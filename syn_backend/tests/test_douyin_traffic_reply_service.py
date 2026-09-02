from __future__ import annotations

import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi_app.services.douyin_traffic_reply_service import (
    DouyinTrafficReplyService,
    normalize_search_video_candidates,
)
from fastapi_app.services.douyin_comment_lifecycle_service import DouyinCommentLifecycleService


class _FakePage:
    def __init__(self):
        self.goto_calls = []
        self.wait_calls = []

    async def goto(self, *args, **kwargs):
        self.goto_calls.append((args, kwargs))

    async def wait_for_timeout(self, value):
        self.wait_calls.append(value)

    async def screenshot(self, **kwargs):
        return None


class _FakeContext:
    def __init__(self):
        self.page = _FakePage()

    async def new_page(self):
        return self.page

    async def close(self):
        return None


class _FakeBrowser:
    async def close(self):
        return None


class _BoundProxy:
    protocol = "http"
    status = "available"


class _AvailableIPService:
    @staticmethod
    def get_ip_for_account(account_id):
        return _BoundProxy()

    @staticmethod
    def get_playwright_proxy_config(bound_ip, **kwargs):
        return {"server": "http://127.0.0.1:7890"}


class DouyinTrafficReplyServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.service = DouyinTrafficReplyService(Path(self.temp_dir.name) / "traffic.db")
        self.lifecycle = DouyinCommentLifecycleService(
            Path(self.temp_dir.name) / "traffic.db",
            Path(self.temp_dir.name) / "pending.jsonl",
            replay_pending=False,
        )
        self.account = {
            "account_id": "douyin-account-1",
            "platform": "douyin",
            "cookie_file": "douyin-account-1.json",
        }
        self.service._account = lambda account_id: dict(self.account)  # type: ignore[method-assign]

    def tearDown(self):
        self.temp_dir.cleanup()

    def _insert_video(self, task_id: int, aweme_id: str = "1234567890") -> int:
        now = "2026-08-28T12:00:00+08:00"
        with closing(self.service._connect()) as conn:
            cursor = conn.execute(
                """
                INSERT INTO douyin_traffic_videos (
                    task_id, keyword, aweme_id, video_url, title, author_name,
                    author_id, cover_url, stats_json, raw_data, status, discovered_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered', ?, ?)
                """,
                (task_id, "育儿", aweme_id, f"https://www.douyin.com/video/{aweme_id}", "测试视频", "测试作者", "author-1", "", "{}", "{}", now, now),
            )
            conn.commit()
            return int(cursor.lastrowid)

    def _insert_comment(self, task_id: int, video_id: int, comment_id: str, text: str) -> int:
        task = self.service.get_task(task_id)
        with closing(self.service._connect()) as conn:
            row = conn.execute(
                "SELECT aweme_id FROM douyin_traffic_videos WHERE id = ?",
                (video_id,),
            ).fetchone()
            cursor = conn.execute(
                """
                INSERT INTO douyin_traffic_comments (
                    task_id, video_id, aweme_id, account_id, comment_id,
                    comment_level, is_author_comment, commenter_id, commenter_name,
                    comment_text, matched_keywords_json, filter_status,
                    raw_data, collected_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?, 'matched', '{}', ?, ?)
                """,
                (
                    task_id,
                    video_id,
                    row["aweme_id"],
                    task["account_id"],
                    comment_id,
                    f"user-{comment_id}",
                    f"用户-{comment_id}",
                    text,
                    '["育儿"]',
                    "2026-08-28T12:00:00+08:00",
                    "2026-08-28T12:00:00+08:00",
                ),
            )
            conn.commit()
            return int(cursor.lastrowid)

    def test_normalize_search_video_candidates_deduplicates_aweme_ids(self):
        result = normalize_search_video_candidates(
            [
                {"video_url": "https://www.douyin.com/video/123", "title": "A"},
                {"aweme_id": "123", "title": "A duplicate"},
                {"video_url": "https://www.douyin.com/search/x?modal_id=456", "title": "B"},
            ],
            "育儿",
        )
        self.assertEqual([item["aweme_id"] for item in result], ["123", "456"])
        self.assertEqual(result[0]["keyword"], "育儿")

    async def test_account_browser_uses_local_network_without_bound_proxy(self):
        class _NoBoundIPService:
            @staticmethod
            def get_ip_for_account(account_id):
                return None

        class _Playwright:
            async def stop(self):
                return None

        playwright_manager = MagicMock()
        playwright_manager.start = AsyncMock(return_value=_Playwright())
        self.account["cookie"] = {"cookies": []}
        context_factory = AsyncMock(return_value=(_FakeBrowser(), _FakeContext(), {"device_id": "device-1"}, {}))
        with patch(
            "fastapi_app.services.douyin_traffic_reply_service.get_ip_pool_service",
            return_value=_NoBoundIPService(),
        ), patch(
            "fastapi_app.services.douyin_traffic_reply_service.async_playwright",
            return_value=playwright_manager,
        ), patch(
            "fastapi_app.services.douyin_traffic_reply_service.create_context_with_policy",
            new=context_factory,
        ), patch(
            "fastapi_app.api.v1.account_warmup.router._build_warmup_launch_kwargs",
            return_value={},
        ):
            await self.service._open_account_browser(self.account)

        kwargs = context_factory.await_args.kwargs
        self.assertTrue(kwargs["disable_proxy"])
        self.assertNotIn("proxy", kwargs["launch_kwargs"])

    async def test_account_browser_uses_local_network_for_direct_binding(self):
        class _DirectBoundIP:
            protocol = "direct"
            status = "available"

        class _DirectIPService:
            @staticmethod
            def get_ip_for_account(account_id):
                return _DirectBoundIP()

            @staticmethod
            def get_playwright_proxy_config(bound_ip):
                raise AssertionError("直连绑定不应读取代理配置")

        class _Playwright:
            async def stop(self):
                return None

        playwright_manager = MagicMock()
        playwright_manager.start = AsyncMock(return_value=_Playwright())
        self.account["cookie"] = {"cookies": []}
        context_factory = AsyncMock(return_value=(_FakeBrowser(), _FakeContext(), {"device_id": "device-1"}, {}))
        with patch(
            "fastapi_app.services.douyin_traffic_reply_service.get_ip_pool_service",
            return_value=_DirectIPService(),
        ), patch(
            "fastapi_app.services.douyin_traffic_reply_service.async_playwright",
            return_value=playwright_manager,
        ), patch(
            "fastapi_app.services.douyin_traffic_reply_service.create_context_with_policy",
            new=context_factory,
        ), patch(
            "fastapi_app.api.v1.account_warmup.router._build_warmup_launch_kwargs",
            return_value={},
        ):
            await self.service._open_account_browser(self.account)

        kwargs = context_factory.await_args.kwargs
        self.assertTrue(kwargs["disable_proxy"])
        self.assertNotIn("proxy", kwargs["launch_kwargs"])

    async def test_create_queue_and_deduplicate_jobs(self):
        task = self.service.create_task(
            name="育儿引流",
            account_id="douyin-account-1",
            keywords=["育儿", "育儿"],
            comment_templates=["这个方法很实用，感谢分享。"],
        )
        video_id = self._insert_video(task["id"])
        first = self.service.queue_jobs(task["id"], [video_id])
        second = self.service.queue_jobs(task["id"], [video_id])

        self.assertEqual(len(first["created"]), 1)
        self.assertEqual(len(second["created"]), 0)
        self.assertEqual(len(second["existing_job_ids"]), 1)
        self.assertEqual(self.service.list_jobs(task["id"])["total"], 1)

    async def test_queue_persists_image_aware_comment_template(self):
        image_path = Path(self.temp_dir.name) / "reply.webp"
        image_path.write_bytes(b"webp-test")
        task = self.service.create_task(
            name="图文引流",
            account_id="douyin-account-1",
            keywords=["育儿"],
            comment_templates=[{"text": "评论附图参考。", "image_paths": [str(image_path)]}],
        )
        video_id = self._insert_video(task["id"], "1231231234")

        queued = self.service.queue_jobs(task["id"], [video_id])

        self.assertEqual(queued["created"][0]["image_paths"], [str(image_path.resolve())])
        self.assertEqual(self.service.get_job(queued["created"][0]["job_id"])["image_paths"], [str(image_path.resolve())])

    async def test_search_task_collects_and_persists_keyword_videos(self):
        task = self.service.create_task(
            name="关键词搜索",
            account_id="douyin-account-1",
            keywords=["育儿", "营养"],
            comment_templates=["测试评论"],
            max_videos_per_keyword=1,
        )
        context = _FakeContext()

        async def fake_open_account_browser(account):
            return None, _FakeBrowser(), context

        cards = [
            [{
                "aweme_id": "1111111111",
                "title": "育儿方法",
                "author_name": "作者一",
                "video_url": "https://www.douyin.com/video/1111111111",
            }],
            [{
                "aweme_id": "2222222222",
                "title": "营养建议",
                "author_name": "作者二",
                "video_url": "https://www.douyin.com/video/2222222222",
            }],
        ]
        with (
            patch.object(self.service, "_open_account_browser", new=fake_open_account_browser),
            patch.object(self.service, "_collect_search_cards", new=AsyncMock(side_effect=cards)),
            patch(
                "fastapi_app.api.v1.account_warmup.router._search_douyin_keyword",
                new=AsyncMock(return_value=True),
            ) as search_mock,
            patch(
                "fastapi_app.api.v1.account_warmup.router._wait_for_douyin_search_videos_loaded",
                new=AsyncMock(),
            ) as wait_mock,
        ):
            result = await self.service.search_task(task["id"])

        self.assertEqual(result["searched_count"], 2)
        self.assertEqual(result["task"]["status"], "ready")
        self.assertEqual(
            [item["aweme_id"] for item in result["videos"]["items"]],
            ["2222222222", "1111111111"],
        )
        self.assertEqual(search_mock.await_args_list[0].args[1], "育儿")
        self.assertEqual(search_mock.await_args_list[1].args[1], "营养")
        self.assertEqual(wait_mock.await_count, 2)

    async def test_queue_skips_video_already_commented_by_account(self):
        task = self.service.create_task(
            name="重复拦截",
            account_id="douyin-account-1",
            keywords=["育儿"],
            comment_templates=["测试评论"],
        )
        video_id = self._insert_video(task["id"], "9876543210")
        with closing(self.service._connect()) as conn:
            conn.execute(
                """
                INSERT INTO douyin_outbound_comments (
                    account_id, cid, aweme_id, video_url, text, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                ("douyin-account-1", "cid-1", "9876543210", "https://www.douyin.com/video/9876543210", "旧评论", "2026-08-28T12:00:00+08:00", "2026-08-28T12:00:00+08:00"),
            )
            conn.commit()

        result = self.service.queue_jobs(task["id"], [video_id])
        self.assertEqual(result["created"], [])
        self.assertIn("已经在此视频下发布过评论", result["skipped"][0]["reason"])

    async def test_send_job_persists_cid_and_marks_video_commented(self):
        task = self.service.create_task(
            name="发送测试",
            account_id="douyin-account-1",
            keywords=["育儿"],
            comment_templates=["测试评论"],
        )
        video_id = self._insert_video(task["id"], "2222222222")
        queued = self.service.queue_jobs(task["id"], [video_id])
        job_id = queued["created"][0]["job_id"]
        context = _FakeContext()

        async def fake_open_account_browser(account):
            return None, _FakeBrowser(), context

        with (
            patch.object(self.service, "_open_account_browser", new=fake_open_account_browser),
            patch.object(self.service, "_daily_sent_count", return_value=0),
            patch.object(self.service, "_already_commented_on_video", return_value=False),
            patch(
                "fastapi_app.services.douyin_traffic_reply_service.get_ip_pool_service",
                return_value=_AvailableIPService(),
            ),
            patch(
                "fastapi_app.api.v1.account_warmup.router._open_comment_panel",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "fastapi_app.api.v1.account_warmup.router._send_comment_in_panel",
                new=AsyncMock(return_value={"record": {"id": 77, "cid": "cid-new"}}),
            ),
        ):
            result = await self.service.send_job(job_id)

        self.assertTrue(result["sent"])
        stored_job = self.service.get_job(job_id)
        self.assertEqual(stored_job["status"], "sent")
        self.assertEqual(stored_job["cid"], "cid-new")
        with closing(self.service._connect()) as conn:
            status = conn.execute("SELECT status FROM douyin_traffic_videos WHERE id = ?", (video_id,)).fetchone()[0]
        self.assertEqual(status, "commented")

    def test_outbound_comment_allows_unbound_local_network(self):
        class _NoBoundIPService:
            @staticmethod
            def get_ip_for_account(account_id):
                return None

        with patch(
            "fastapi_app.services.douyin_traffic_reply_service.get_ip_pool_service",
            return_value=_NoBoundIPService(),
        ):
            network = self.service._resolve_traffic_network("douyin-account-1")

        self.assertEqual(network["mode"], "unbound_default")
        self.assertIsNone(network["proxy"])

    def test_outbound_comment_allows_direct_binding(self):
        class _DirectBoundIP:
            protocol = "direct"
            status = "available"

        class _DirectIPService:
            @staticmethod
            def get_ip_for_account(account_id):
                return _DirectBoundIP()

            @staticmethod
            def get_playwright_proxy_config(bound_ip):
                raise AssertionError("直连绑定不应读取代理配置")

        with patch(
            "fastapi_app.services.douyin_traffic_reply_service.get_ip_pool_service",
            return_value=_DirectIPService(),
        ):
            network = self.service._resolve_traffic_network("douyin-account-1")

        self.assertEqual(network["mode"], "bound_direct")
        self.assertIsNone(network["proxy"])

    async def test_collect_comments_keeps_only_normalized_rows_and_upserts_duplicates(self):
        task = self.service.create_task(
            name="评论采集测试",
            account_id="douyin-account-1",
            keywords=["育儿", "营养"],
            comment_templates=["测试评论"],
        )
        video_id = self._insert_video(task["id"], "3333333333")
        fake_context = object()
        fake_page = _FakePage()

        async def fake_open_account_browser(account):
            return None, _FakeBrowser(), _FakeContext()

        payloads = [
            {
                "comments": [
                    {"cid": "c1", "text": "育儿营养怎么搭配？", "user": {"uid": "u1", "nickname": "用户一"}, "digg_count": 3},
                    {"cid": "c2", "text": "二级回复", "reply_id": "c1", "user": {"uid": "u2", "nickname": "用户二"}},
                    {"cid": "c3", "text": "作者补充说明", "label_text": "作者", "user": {"uid": "author-1", "nickname": "测试作者"}},
                ]
            },
            {
                "comments": [
                    {"cid": "c1", "text": "育儿营养怎么搭配？已更新", "user": {"uid": "u1", "nickname": "用户一"}, "digg_count": 8},
                ]
            },
        ]
        fetch_mock = AsyncMock(side_effect=payloads)

        async def fake_new_page():
            return fake_page

        fake_context_obj = _FakeContext()
        fake_context_obj.new_page = fake_new_page  # type: ignore[method-assign]

        with (
            patch.object(self.service, "_open_account_browser", new=AsyncMock(return_value=(None, _FakeBrowser(), fake_context_obj))),
            patch.object(self.service, "_fetch_traffic_comments", new=fetch_mock),
        ):
            first = await self.service.collect_comments(task["id"], video_ids=[video_id], limit=20)
            second = await self.service.collect_comments(task["id"], video_ids=[video_id], limit=20)

        self.assertEqual(first["comments_collected"], 2)
        self.assertEqual(first["matched_count"], 1)
        self.assertEqual(first["excluded_count"], 1)
        self.assertEqual(second["comments_collected"], 1)
        self.assertEqual(second["comments"]["total"], 2)
        item = next(comment for comment in second["comments"]["items"] if comment["comment_id"] == "c1")
        self.assertEqual(item["comment_text"], "育儿营养怎么搭配？已更新")
        self.assertEqual(item["like_count"], 8)
        self.assertEqual(item["filter_status"], "matched")
        self.assertEqual(fetch_mock.await_count, 2)

    async def test_analyze_comments_persists_ai_result_and_isolates_failures(self):
        task = self.service.create_task(
            name="AI 评论分析",
            account_id="douyin-account-1",
            keywords=["育儿"],
            comment_templates=["可以参考作品中的方法。"],
        )
        video_id = self._insert_video(task["id"], "4444444444")
        first_id = self._insert_comment(task["id"], video_id, "c1", "这个方法怎么用？")
        second_id = self._insert_comment(task["id"], video_id, "c2", "请问这个多少钱？")

        async def fake_analyze(comment, context):
            if comment["comment_id"] == "c2":
                raise RuntimeError("模型超时")
            return {
                "decision": "auto_reply",
                "intent": "usage_question",
                "confidence": 0.95,
                "reply": "可以参考作品中的操作步骤。",
                "risk_flags": [],
                "facts_used": ["作品中的操作步骤"],
                "reason": "评论与任务关键词相关",
                "model_name": "test-model",
            }

        with patch.object(
            self.service._comment_ai_service,
            "analyze_traffic_comment",
            new=AsyncMock(side_effect=fake_analyze),
        ) as analyze_mock:
            result = await self.service.analyze_comments(
                task["id"], comment_ids=[first_id, second_id]
            )

        self.assertEqual(result["requested_count"], 2)
        self.assertEqual(result["analyzed_count"], 2)
        self.assertEqual(result["failed_count"], 1)
        self.assertEqual(analyze_mock.await_count, 2)
        first = self.service.list_comments(task["id"])["items"]
        by_id = {item["id"]: item for item in first}
        self.assertEqual(by_id[first_id]["ai_status"], "approved")
        self.assertEqual(by_id[first_id]["ai_reply"], "可以参考作品中的操作步骤。")
        self.assertEqual(by_id[first_id]["ai_risk_flags"], [])
        self.assertEqual(by_id[first_id]["ai_facts_used"], ["作品中的操作步骤"])
        self.assertEqual(by_id[second_id]["ai_status"], "failed")
        self.assertIn("模型超时", by_id[second_id]["ai_error"])

        with patch.object(
            self.service._comment_ai_service,
            "analyze_traffic_comment",
            new=AsyncMock(side_effect=AssertionError("不应重复分析")),
        ) as second_mock:
            cached = await self.service.analyze_comments(
                task["id"], comment_ids=[first_id]
            )
        self.assertEqual(cached["comments"]["items"][0]["ai_status"], "approved")
        second_mock.assert_not_awaited()

    async def test_update_comment_draft_persists_manual_review_state(self):
        task = self.service.create_task(
            name="草稿编辑",
            account_id="douyin-account-1",
            keywords=["育儿"],
            comment_templates=["参考作品内容。"],
        )
        video_id = self._insert_video(task["id"], "5555555555")
        comment_id = self._insert_comment(task["id"], video_id, "c1", "怎么使用？")

        updated = self.service.update_comment_draft(
            task["id"], comment_id, "可以先按照作品中的步骤操作。"
        )

        self.assertEqual(updated["ai_status"], "manual_review")
        self.assertEqual(updated["ai_decision"], "manual_review")
        self.assertEqual(updated["ai_reply"], "可以先按照作品中的步骤操作。")
        with self.assertRaisesRegex(ValueError, "回复草稿不能为空"):
            self.service.update_comment_draft(task["id"], comment_id, " ")

    async def test_comment_reply_requires_manual_queue_and_uses_platform_ids(self):
        task = self.service.create_task(
            name="外部评论回复",
            account_id="douyin-account-1",
            keywords=["育儿"],
            comment_templates=["参考作品内容。"],
        )
        video_id = self._insert_video(task["id"], "6666666666")
        comment_id = self._insert_comment(task["id"], video_id, "platform-comment-1", "怎么使用？")
        self.service.update_comment_draft(task["id"], comment_id, "可以参考作品中的操作步骤。")

        queued = self.service.queue_comment_reply(task["id"], comment_id)
        self.assertFalse(queued["deduplicated"])
        self.assertEqual(queued["job"]["status"], "queued")
        self.assertEqual(queued["job"]["aweme_id"], "6666666666")
        self.assertEqual(queued["job"]["comment_id"], "platform-comment-1")

        class _BoundIP:
            protocol = "http"
            status = "available"

        class _IPService:
            @staticmethod
            def get_ip_for_account(account_id):
                return _BoundIP()

            @staticmethod
            def get_playwright_proxy_config(bound_ip):
                return {"server": "http://127.0.0.1:7890"}

        from fastapi_app.services.comment_reply_service import comment_reply_service

        with (
            patch("fastapi_app.services.douyin_traffic_reply_service.get_ip_pool_service", return_value=_IPService()),
            patch.object(
                comment_reply_service,
                "_send_douyin_reply",
                new=AsyncMock(return_value={"provider": "test", "http_status": 200, "status_code": 0}),
            ) as send_mock,
            patch.object(comment_reply_service, "_is_douyin_reply_success", return_value=True),
        ):
            sent = await self.service.send_comment_reply_job(queued["job"]["id"])

        self.assertTrue(sent["sent"])
        send_mock.assert_awaited_once()
        effective_comment = send_mock.await_args.args[0]
        self.assertEqual(effective_comment["video_id"], "6666666666")
        self.assertEqual(effective_comment["comment_id"], "platform-comment-1")
        self.assertEqual(self.service._traffic_comment_reply_job(queued["job"]["id"])["status"], "sent")

    def test_comment_reply_allows_unbound_local_network(self):
        class _IPService:
            @staticmethod
            def get_ip_for_account(account_id):
                return None

        with patch("fastapi_app.services.douyin_traffic_reply_service.get_ip_pool_service", return_value=_IPService()):
            network = self.service._resolve_traffic_network("douyin-account-1")

        self.assertEqual(network["mode"], "unbound_default")
        self.assertIsNone(network["proxy"])

    async def test_skip_comment_reply_returns_comment_to_manual_review_and_can_be_requeued(self):
        task = self.service.create_task(
            name="跳过回复任务",
            account_id="douyin-account-1",
            keywords=["育儿"],
            comment_templates=["参考作品内容。"],
        )
        video_id = self._insert_video(task["id"], "7878787878")
        comment_id = self._insert_comment(task["id"], video_id, "skip-comment", "怎么使用？")
        self.service.update_comment_draft(task["id"], comment_id, "可以参考作品中的步骤。")
        queued = self.service.queue_comment_reply(task["id"], comment_id)

        skipped = self.service.skip_comment_reply_job(queued["job"]["id"])

        self.assertEqual(skipped["status"], "skipped")
        comment = next(
            item for item in self.service.list_comments(task["id"])["items"] if item["id"] == comment_id
        )
        self.assertEqual(comment["ai_status"], "manual_review")

        requeued = self.service.queue_comment_reply(task["id"], comment_id)
        self.assertTrue(requeued["deduplicated"])
        self.assertEqual(requeued["job"]["id"], queued["job"]["id"])
        self.assertEqual(requeued["job"]["status"], "queued")

    async def test_skip_comment_reply_rejects_sent_or_sending_job(self):
        task = self.service.create_task(
            name="跳过状态校验",
            account_id="douyin-account-1",
            keywords=["育儿"],
            comment_templates=["参考作品内容。"],
        )
        video_id = self._insert_video(task["id"], "7979797979")
        comment_id = self._insert_comment(task["id"], video_id, "sending-comment", "怎么使用？")
        self.service.update_comment_draft(task["id"], comment_id, "可以参考作品中的步骤。")
        queued = self.service.queue_comment_reply(task["id"], comment_id)

        with closing(self.service._connect()) as conn:
            conn.execute(
                "UPDATE douyin_traffic_comment_reply_jobs SET status = 'sending' WHERE id = ?",
                (queued["job"]["id"],),
            )
            conn.commit()

        with self.assertRaisesRegex(ValueError, "sending.*不能跳过"):
            self.service.skip_comment_reply_job(queued["job"]["id"])

    async def test_skip_outbound_comment_job_restores_video_and_rejects_sending_job(self):
        task = self.service.create_task(
            name="跳过引流评论",
            account_id="douyin-account-1",
            keywords=["育儿"],
            comment_templates=["参考作品内容。"],
        )
        video_id = self._insert_video(task["id"], "8080808080")
        queued = self.service.queue_jobs(task["id"], [video_id])
        job_id = queued["created"][0]["job_id"]

        skipped = self.service.skip_job(job_id)

        self.assertEqual(skipped["status"], "skipped")
        with closing(self.service._connect()) as conn:
            video_status = conn.execute(
                "SELECT status FROM douyin_traffic_videos WHERE id = ?",
                (video_id,),
            ).fetchone()[0]
        self.assertEqual(video_status, "discovered")

        next_video_id = self._insert_video(task["id"], "8181818181")
        next_queued = self.service.queue_jobs(task["id"], [next_video_id])
        next_job_id = next_queued["created"][0]["job_id"]
        with closing(self.service._connect()) as conn:
            conn.execute(
                "UPDATE douyin_traffic_reply_jobs SET status = 'sending' WHERE id = ?",
                (next_job_id,),
            )
            conn.commit()

        with self.assertRaisesRegex(ValueError, "sending.*不能跳过"):
            self.service.skip_job(next_job_id)

    async def test_comment_reply_blocks_same_external_comment_in_another_task(self):
        first = self.service.create_task(
            name="任务一",
            account_id="douyin-account-1",
            keywords=["育儿"],
            comment_templates=["参考作品内容。"],
        )
        second = self.service.create_task(
            name="任务二",
            account_id="douyin-account-1",
            keywords=["育儿"],
            comment_templates=["参考作品内容。"],
        )
        first_video = self._insert_video(first["id"], "8888888888")
        second_video = self._insert_video(second["id"], "8888888888")
        first_comment = self._insert_comment(first["id"], first_video, "same-platform-comment", "怎么使用？")
        second_comment = self._insert_comment(second["id"], second_video, "same-platform-comment", "怎么使用？")
        self.service.update_comment_draft(first["id"], first_comment, "参考作品中的步骤。")
        self.service.update_comment_draft(second["id"], second_comment, "参考作品中的步骤。")

        self.service.queue_comment_reply(first["id"], first_comment)
        with self.assertRaisesRegex(ValueError, "其他引流任务"):
            self.service.queue_comment_reply(second["id"], second_comment)

    async def test_comment_reply_respects_daily_limit_before_network_send(self):
        task = self.service.create_task(
            name="每日限制",
            account_id="douyin-account-1",
            keywords=["育儿"],
            comment_templates=["参考作品内容。"],
            daily_send_limit=1,
        )
        video_id = self._insert_video(task["id"], "9999999999")
        comment_id = self._insert_comment(task["id"], video_id, "limit-comment", "怎么使用？")
        self.service.update_comment_draft(task["id"], comment_id, "参考作品中的步骤。")
        queued = self.service.queue_comment_reply(task["id"], comment_id)

        with patch.object(self.service, "_daily_sent_count", return_value=1):
            with self.assertRaisesRegex(ValueError, "每日最多发送 1 条"):
                await self.service.send_comment_reply_job(queued["job"]["id"])

        self.assertEqual(self.service._traffic_comment_reply_job(queued["job"]["id"])["status"], "queued")


if __name__ == "__main__":
    unittest.main()
