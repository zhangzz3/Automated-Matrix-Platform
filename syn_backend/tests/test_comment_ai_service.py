import asyncio
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi_app.services.comment_ai_service import CommentAIService
from fastapi_app.services.comment_reply_service import CommentReplyService


class CommentAIServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "database.db"

    def tearDown(self):
        self.temp_dir.cleanup()

    async def test_secondary_comment_is_ignored_without_calling_model(self):
        service = CommentAIService(self.db_path)
        service._complete = AsyncMock(side_effect=AssertionError("secondary comment must not call AI"))

        result = await service.analyze_comment(
            {"comment_level": 2, "comment_text": "楼中楼", "is_author_comment": False},
            {"approval_status": "ready"},
        )

        self.assertEqual(result["decision"], "ignore")
        self.assertEqual(result["intent"], "secondary_comment")
        service._complete.assert_not_awaited()

    async def test_local_risk_gate_overrides_model_auto_reply(self):
        service = CommentAIService(self.db_path)
        service._config_for = lambda purpose: {"api_key": "test", "model_name": "text-model"}
        service._complete = AsyncMock(
            return_value={
                "content": '{"decision":"auto_reply","intent":"price","confidence":0.99,"reply":"很便宜","risk_flags":[],"facts_used":[],"reason":""}',
                "model_name": "test-model",
            }
        )

        result = await service.analyze_comment(
            {"comment_level": 1, "comment_text": "多少钱？", "is_author_comment": False},
            {"approval_status": "ready"},
        )

        self.assertEqual(result["decision"], "manual_review")
        self.assertIn("多少钱", result["risk_flags"])

    async def test_traffic_comment_analysis_returns_reviewable_draft(self):
        service = CommentAIService(self.db_path)
        service._config_for = lambda purpose: {"api_key": "test", "model_name": "text-model"}
        service._complete = AsyncMock(
            return_value={
                "content": (
                    '{"decision":"auto_reply","intent":"usage_question",'
                    '"confidence":0.93,"reply":"可以参考作品中的操作步骤。",'
                    '"risk_flags":[],"facts_used":["作品中的操作步骤"],'
                    '"reason":"评论与任务关键词相关"}'
                ),
                "model_name": "test-model",
            }
        )

        result = await service.analyze_traffic_comment(
            {
                "comment_level": 1,
                "is_author_comment": False,
                "comment_text": "这个方法怎么用？",
                "commenter_name": "访客",
                "like_count": 2,
                "aweme_id": "123",
                "title": "育儿方法分享",
            },
            {
                "keywords": ["育儿"],
                "comment_templates": ["可以参考作品中的操作步骤。"],
            },
        )

        self.assertEqual(result["decision"], "auto_reply")
        self.assertEqual(result["reply"], "可以参考作品中的操作步骤。")
        self.assertEqual(result["facts_used"], ["作品中的操作步骤"])
        service._complete.assert_awaited_once()

    async def test_traffic_author_comment_is_ignored_without_calling_model(self):
        service = CommentAIService(self.db_path)
        service._complete = AsyncMock(side_effect=AssertionError("作者评论不应调用 AI"))

        result = await service.analyze_traffic_comment(
            {
                "comment_level": 1,
                "is_author_comment": True,
                "comment_text": "作者补充",
            },
            {"keywords": [], "comment_templates": []},
        )

        self.assertEqual(result["decision"], "ignore")
        self.assertEqual(result["intent"], "author_comment")
        service._complete.assert_not_awaited()

    async def test_model_list_fields_are_normalized_without_character_splitting(self):
        service = CommentAIService(self.db_path)
        service._config_for = lambda purpose: {"api_key": "test", "model_name": "text-model"}
        service._complete = AsyncMock(
            return_value={
                "content": (
                    '{"decision":"manual_review","intent":"usage_question",'
                    '"confidence":0.9,"reply":"请以作品信息为准",'
                    '"risk_flags":"需要人工确认\\n信息不足",'
                    '"facts_used":"事实一\\n事实二","reason":"资料不足"}'
                ),
                "model_name": "test-model",
            }
        )

        result = await service.analyze_comment(
            {"comment_level": 1, "comment_text": "这个怎么用？", "is_author_comment": False},
            {"approval_status": "ready"},
        )

        self.assertEqual(result["risk_flags"], ["需要人工确认", "信息不足"])
        self.assertEqual(result["facts_used"], ["事实一", "事实二"])

    async def test_profile_is_cached_by_source_hash(self):
        service = CommentAIService(self.db_path)
        service._config_for = lambda purpose: {"api_key": "test", "model_name": "vision-model"}
        service._prepare_video_evidence = AsyncMock(
            return_value={
                "source": "local_video",
                "duration": 10.0,
                "width": 720,
                "height": 1280,
                "frame_count": 2,
                "frame_hashes": ["frame-a", "frame-b"],
                "transcript": "视频字幕",
                "transcript_status": "completed",
                "frames": [],
            }
        )
        service._complete = AsyncMock(
            return_value={
                "content": '{"summary":"测试商品","facts":["事实一"],"faq":[],"forbidden_claims":[],"missing_facts":[],"confidence":0.9}',
                "model_name": "vision-model",
            }
        )
        video = {"platform": "douyin", "account_id": "a", "video_id": "v", "title": "标题"}

        first = await service.analyze_product_profile(video)
        second = await service.analyze_product_profile(video)

        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(service._complete.await_count, 1)

    def test_legacy_profile_list_fields_are_normalized_on_read_and_save(self):
        service = CommentAIService(self.db_path)
        with service._connect() as conn:
            conn.execute(
                """
                INSERT INTO comment_ai_profiles (
                    platform, account_id, video_id, source_hash, profile_json,
                    model_name, analyzed_at, last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    "douyin",
                    "account-a",
                    "video-a",
                    "legacy-hash",
                    '{"summary":"商品","facts":"事实一\\n事实二","faq":"[\\"问题一\\"]",'
                    '"forbidden_claims":"不要承诺","missing_facts":null,"analysis_warnings":"旧警告"}',
                    "legacy-model",
                    "2026-08-27T12:00:00+08:00",
                ),
            )

        profile = service.get_profile(platform="douyin", account_id="account-a", video_id="video-a")

        self.assertIsNotNone(profile)
        self.assertEqual(profile["facts"], ["事实一", "事实二"])
        self.assertEqual(profile["faq"], ["问题一"])
        self.assertEqual(profile["forbidden_claims"], ["不要承诺"])
        self.assertEqual(profile["missing_facts"], [])
        self.assertEqual(profile["analysis_warnings"], ["旧警告"])

        saved = service.save_profile(
            platform="douyin",
            account_id="account-a",
            video_id="video-a",
            profile={
                "summary": "商品",
                "facts": profile["facts"],
                "faq": profile["faq"],
                "forbidden_claims": profile["forbidden_claims"],
                "missing_facts": profile["missing_facts"],
                "analysis_warnings": profile["analysis_warnings"],
                "approval_status": "ready",
            },
        )

        self.assertEqual(saved["approval_status"], "ready")
        self.assertIsInstance(saved["facts"], list)
        self.assertIsInstance(saved["forbidden_claims"], list)

    async def test_forced_profile_regeneration_requires_confirmation_again(self):
        service = CommentAIService(self.db_path)
        service._config_for = lambda purpose: {"api_key": "test", "model_name": "vision-model"}
        service._prepare_video_evidence = AsyncMock(
            return_value={
                "source": "local_video",
                "duration": 10.0,
                "width": 720,
                "height": 1280,
                "frame_count": 2,
                "frame_hashes": ["frame-a", "frame-b"],
                "transcript": "视频字幕",
                "transcript_status": "completed",
                "frames": [],
            }
        )
        service._complete = AsyncMock(
            return_value={
                "content": '{"summary":"测试商品","facts":["事实一"],"faq":[],"forbidden_claims":[],"missing_facts":[],"confidence":0.9}',
                "model_name": "vision-model",
            }
        )
        video = {"platform": "douyin", "account_id": "a", "video_id": "v", "title": "标题"}

        await service.analyze_product_profile(video)
        service.save_profile(
            platform="douyin",
            account_id="a",
            video_id="v",
            profile={"summary": "测试商品", "facts": ["事实一"], "approval_status": "ready"},
        )
        regenerated = await service.analyze_product_profile(video, force=True)

        self.assertFalse(regenerated["cached"])
        self.assertEqual(regenerated["approval_status"], "review")
        self.assertEqual(service._complete.await_count, 2)

    def test_mysql_model_config_uses_requested_priority(self):
        service = CommentAIService(self.db_path)

        class FakeResult:
            def mappings(self):
                return self

            def all(self):
                return [
                    {
                        "service_type": "chat",
                        "api_key": "chat-key",
                        "base_url": "https://chat.example/v1",
                        "model_name": "chat-model",
                        "extra_config": "{}",
                    },
                    {
                        "service_type": "comment_reply_text",
                        "api_key": "comment-key",
                        "base_url": "https://comment.example/v1",
                        "model_name": "comment-model",
                        "extra_config": "{}",
                    },
                ]

        class FakeConnection:
            def execute(self, statement, params):
                self.statement = statement
                self.params = params
                return FakeResult()

        class FakeConnectionContext:
            def __init__(self):
                self.connection = FakeConnection()

            def __enter__(self):
                return self.connection

            def __exit__(self, exc_type, exc, traceback):
                return False

        with (
            patch("fastapi_app.db.runtime.mysql_enabled", return_value=True),
            patch("fastapi_app.db.runtime.sa_connection", return_value=FakeConnectionContext()),
        ):
            config = service._load_config(["comment_reply_text", "chat"])

        self.assertEqual(config["service_type"], "comment_reply_text")
        self.assertEqual(config["api_key"], "comment-key")

    def test_video_candidates_ignore_cover_audio_and_page_urls(self):
        raw_data = {
            "cover": {"url_list": ["https://cdn.example/cover.jpg"]},
            "music": {"play_url": "https://cdn.example/music.mp3"},
            "video": {
                "play_addr": {
                    "url_list": [
                        "https://v11-cold-src.douyinvod.com/video/no-extension",
                    ]
                },
                "bit_rate": [
                    {
                        "play_addr": {
                            "url_list": ["https://creator.douyin.com/aweme/v1/play/video"]
                        }
                    }
                ],
            },
        }

        candidates = CommentAIService._collect_video_candidates(raw_data, "raw_data")

        self.assertEqual(
            candidates,
            [
                "https://v11-cold-src.douyinvod.com/video/no-extension",
                "https://creator.douyin.com/aweme/v1/play/video",
            ],
        )
        self.assertFalse(
            CommentAIService._is_video_candidate(
                "https://www.douyin.com/video/7667054903889595683", "video_url"
            )
        )
        self.assertFalse(
            CommentAIService._is_video_candidate(
                "https://www.tiktok.com/tiktokstudio/content", "video_url"
            )
        )

    def test_video_download_rejects_html_and_accepts_mp4_header(self):
        class FakeResponse:
            def __init__(self, content_type, body):
                self.headers = type(
                    "Headers",
                    (),
                    {"get_content_type": lambda self: content_type},
                )()
                self._stream = io.BytesIO(body)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                return False

            def read(self, size):
                return self._stream.read(size)

        with tempfile.TemporaryDirectory() as temp_name:
            target = Path(temp_name) / "source-video"
            with patch(
                "urllib.request.urlopen",
                return_value=FakeResponse("text/html", b"<html>error</html>"),
            ):
                with self.assertRaisesRegex(ValueError, "非视频内容"):
                    CommentAIService._download_video("https://example.invalid/video", target)

            body = b"....ftypisom" + b"0" * 2048
            with patch(
                "urllib.request.urlopen",
                return_value=FakeResponse("video/mp4", body),
            ):
                CommentAIService._download_video("https://cdn.example/video", target)
            self.assertEqual(target.read_bytes(), body)

    async def test_video_evidence_tries_next_playback_url_after_download_failure(self):
        service = CommentAIService(self.db_path)
        service._config_for = lambda purpose: {"api_key": "test", "model_name": "text-model"}
        service._transcribe_audio = AsyncMock(return_value={"text": "", "status": "no_audio"})
        service._download_video = unittest.mock.Mock(
            side_effect=[ValueError("403 forbidden"), None]
        )
        service._extract_frames = unittest.mock.Mock(
            return_value=[
                {
                    "sha256": "frame-1",
                    "content": {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}},
                }
            ]
        )

        with patch(
            "fastapi_app.services.comment_ai_service.probe_video_metadata",
            return_value={"duration": 9.0, "width": 720, "height": 1280},
        ):
            evidence = await service._prepare_video_evidence(
                {
                    "raw_data": {
                        "video": {
                            "play_addr": {
                                "url_list": [
                                    "https://first.example/play",
                                    "https://second.example/play",
                                ]
                            }
                        }
                    }
                }
            )

        self.assertEqual(evidence["source"], "downloaded_video")
        self.assertEqual(evidence["frame_count"], 1)
        self.assertEqual(service._download_video.call_count, 2)
        self.assertEqual(service._download_video.call_args_list[1].args[0], "https://second.example/play")

    async def test_video_evidence_uses_account_browser_for_cdn_urls(self):
        service = CommentAIService(self.db_path)
        service._config_for = lambda purpose: {"api_key": "test", "model_name": "text-model"}
        service._transcribe_audio = AsyncMock(return_value={"text": "", "status": "no_audio"})
        service._download_video_with_browser = AsyncMock(
            side_effect=[ValueError("视频地址返回 HTTP 403"), None]
        )
        service._download_video = unittest.mock.Mock(
            side_effect=AssertionError("account video must not use direct urllib")
        )
        service._extract_frames = unittest.mock.Mock(
            return_value=[
                {
                    "sha256": "frame-1",
                    "content": {
                        "type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64,AA=="},
                    },
                }
            ]
        )

        with patch(
            "fastapi_app.services.comment_ai_service.probe_video_metadata",
            return_value={"duration": 9.0, "width": 720, "height": 1280},
        ):
            evidence = await service._prepare_video_evidence(
                {
                    "account_context": {"account_id": "account-a", "cookie": {"cookies": []}},
                    "raw_data": {
                        "video": {
                            "play_addr": {
                                "url_list": [
                                    "https://first.example/play",
                                    "https://second.example/play",
                                ]
                            }
                        }
                    },
                }
            )

        self.assertEqual(evidence["source"], "downloaded_video")
        self.assertEqual(service._download_video_with_browser.await_count, 2)
        self.assertEqual(
            service._download_video_with_browser.await_args_list[1].args[0],
            "https://second.example/play",
        )
        service._download_video.assert_not_called()

    async def test_browser_video_download_accepts_mp4_response(self):
        service = CommentAIService(self.db_path)
        body = b"....ftypisom" + b"0" * 2048

        class FakeResponse:
            status = 200
            headers = {"content-type": "video/mp4"}

            async def body(self):
                return body

            async def dispose(self):
                return None

        class FakeRequest:
            async def get(self, url, **kwargs):
                self.url = url
                self.kwargs = kwargs
                return FakeResponse()

        class FakeContext:
            request = FakeRequest()

            async def close(self):
                return None

        class FakeBrowser:
            async def close(self):
                return None

        class FakePlaywright:
            async def stop(self):
                return None

        class FakePlaywrightFactory:
            async def start(self):
                return FakePlaywright()

        with tempfile.TemporaryDirectory() as temp_name:
            target = Path(temp_name) / "source-video"
            with (
                patch(
                    "utils.playwright_provider.async_playwright",
                    return_value=FakePlaywrightFactory(),
                ),
                patch(
                    "myUtils.account_network.resolve_account_network",
                    return_value={"mode": "unbound_direct"},
                ),
                patch(
                    "myUtils.playwright_context_factory.create_context_with_policy",
                    new=AsyncMock(return_value=(FakeBrowser(), FakeContext(), None, {})),
                ),
            ):
                await service._download_video_with_browser(
                    "https://creator.example/video",
                    target,
                    {"account_id": "account-a", "cookie": {"cookies": []}},
                )

            self.assertEqual(target.read_bytes(), body)

    async def test_browser_video_download_reports_http_error(self):
        service = CommentAIService(self.db_path)

        class FakeResponse:
            status = 403
            headers = {"content-type": "text/html"}

            async def body(self):
                return b""

            async def dispose(self):
                return None

        class FakeRequest:
            async def get(self, url, **kwargs):
                return FakeResponse()

        class FakeContext:
            request = FakeRequest()

            async def close(self):
                return None

        class FakeBrowser:
            async def close(self):
                return None

        class FakePlaywright:
            async def stop(self):
                return None

        class FakePlaywrightFactory:
            async def start(self):
                return FakePlaywright()

        with tempfile.TemporaryDirectory() as temp_name:
            target = Path(temp_name) / "source-video"
            with (
                patch(
                    "utils.playwright_provider.async_playwright",
                    return_value=FakePlaywrightFactory(),
                ),
                patch(
                    "myUtils.account_network.resolve_account_network",
                    return_value={"mode": "unbound_direct"},
                ),
                patch(
                    "myUtils.playwright_context_factory.create_context_with_policy",
                    new=AsyncMock(return_value=(FakeBrowser(), FakeContext(), None, {})),
                ),
            ):
                with self.assertRaisesRegex(ValueError, "HTTP 403"):
                    await service._download_video_with_browser(
                        "https://creator.example/video",
                        target,
                        {"account_id": "account-a", "cookie": {"cookies": []}},
                    )

    async def test_volcengine_audio_uses_chat_completion_input(self):
        service = CommentAIService(self.db_path)
        service._ffmpeg_required = lambda: "ffmpeg"
        service._complete = AsyncMock(
            return_value={"content": "这是一段中文音频", "model_name": "doubao-model"}
        )

        with tempfile.TemporaryDirectory() as temp_name:
            work_dir = Path(temp_name)

            def fake_ffmpeg(*args, **kwargs):
                (work_dir / "audio.mp3").write_bytes(b"audio")
                return SimpleNamespace(returncode=0, stderr="")

            with patch("subprocess.run", side_effect=fake_ffmpeg):
                result = await service._transcribe_audio(
                    work_dir / "source-video",
                    work_dir,
                    {
                        "api_key": "test-key",
                        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
                        "model_name": "doubao-model",
                    },
                )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["text"], "这是一段中文音频")
        messages = service._complete.await_args.args[1]
        audio_content = messages[1]["content"][1]
        self.assertEqual(audio_content["type"], "input_audio")
        self.assertEqual(audio_content["input_audio"]["format"], "mp3")


class CommentReplyAIWorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.service = CommentReplyService(Path(self.temp_dir.name) / "database.db")
        with self.service._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS video_analytics (
                    platform TEXT,
                    account_id TEXT,
                    video_id TEXT,
                    thumbnail TEXT,
                    cover_url TEXT,
                    last_updated TEXT,
                    collected_at TEXT
                )
                """
            )

    def tearDown(self):
        self.temp_dir.cleanup()

    @staticmethod
    def _comment(**overrides):
        value = {
            "platform": "douyin",
            "account_id": "account-a",
            "account_uid": None,
            "account_sec_uid": None,
            "account_unique_id": "author-a",
            "account_name": "作者",
            "video_id": "video-a",
            "video_title": "测试商品",
            "comment_id": "comment-a",
            "parent_comment_id": "",
            "reply_to_reply_id": None,
            "comment_level": 1,
            "is_author_comment": False,
            "commenter_id": "visitor-a",
            "commenter_name": "访客",
            "comment_text": "怎么使用？",
            "like_count": 0,
            "comment_time": "",
            "collected_at": "2026-08-27T10:00:00+08:00",
            "status": "new",
            "matched_rule_id": None,
            "matched_delete_rule_id": None,
            "suggested_reply": None,
            "raw_data": "{}",
        }
        value.update(overrides)
        return value

    async def test_unapproved_profile_blocks_ai_send(self):
        stored = self.service._upsert_comment(self._comment())
        self.service._find_account = lambda account_id, platform: {"account_id": account_id, "platform": platform}
        self.service.save_ai_profile(
            account_id="account-a",
            video_id="video-a",
            profile={"summary": "商品", "facts": ["事实"], "approval_status": "draft"},
        )
        self.service._comment_ai_service.analyze_comment = AsyncMock(side_effect=AssertionError("must not analyze"))

        result = await self.service.analyze_comment_with_ai(stored["id"], queue_for_send=True)

        self.assertFalse(result["queued"])
        self.assertEqual(result["comment"]["ai_status"], "profile_required")
        self.service._comment_ai_service.analyze_comment.assert_not_awaited()

    def test_ready_profile_is_persisted_and_clears_stale_profile_gate(self):
        stored = self.service._upsert_comment(self._comment())
        self.service._update_ai_result(
            stored["id"],
            ai_status="profile_required",
            payload={
                "decision": "manual_review",
                "intent": "profile_required",
                "confidence": 0.0,
                "reply": "",
                "risk_flags": ["profile_not_ready"],
                "facts_used": [],
                "reason": "作品商品画像尚未确认，不能自动回复",
                "model_name": None,
            },
        )
        self.service._find_account = lambda account_id, platform: {
            "account_id": account_id,
            "platform": platform,
            "user_id": "author-a",
        }

        saved = self.service.save_ai_profile(
            account_id="account-a",
            video_id="video-a",
            profile={"summary": "商品", "facts": ["事实"], "approval_status": "ready"},
        )
        persisted = self.service.get_ai_profile(account_id="account-a", video_id="video-a")
        refreshed_comment = self.service.get_comment(stored["id"])

        self.assertEqual(saved["approval_status"], "ready")
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted["approval_status"], "ready")
        self.assertEqual(refreshed_comment["ai_status"], "not_analyzed")
        self.assertIsNone(refreshed_comment["ai_reason"])

    async def test_confirming_profile_preserves_video_evidence_metadata(self):
        self.service._comment_ai_service._prepare_video_evidence = AsyncMock(
            return_value={
                "source": "local_video",
                "duration": 12.0,
                "width": 720,
                "height": 1280,
                "frame_count": 3,
                "frame_hashes": ["a", "b", "c"],
                "transcript": "完整音频转写",
                "transcript_status": "completed",
                "frames": [],
            }
        )
        self.service._comment_ai_service._config_for = lambda purpose: {
            "api_key": "test",
            "model_name": "vision-model",
        }
        self.service._comment_ai_service._complete = AsyncMock(
            return_value={
                "content": '{"summary":"商品","facts":["事实"],"faq":[],"forbidden_claims":[],"missing_facts":[],"confidence":0.9}',
                "model_name": "vision-model",
            }
        )
        self.service._find_account = lambda account_id, platform: {
            "account_id": account_id,
            "platform": platform,
        }

        await self.service.analyze_ai_profile(account_id="account-a", video_id="video-a")
        saved = self.service.save_ai_profile(
            account_id="account-a",
            video_id="video-a",
            profile={"summary": "商品", "facts": ["事实"], "approval_status": "ready"},
        )

        self.assertEqual(saved["approval_status"], "ready")
        self.assertEqual(saved["analysis_scope"], "full_video")
        self.assertEqual(saved["transcript_status"], "completed")
        self.assertEqual(saved["transcript"], "完整音频转写")
        self.assertEqual(saved["model_name"], "vision-model")

    async def test_comment_analysis_uses_confirmed_profile_after_account_rebind(self):
        stored = self.service._upsert_comment(self._comment(account_id="account-old", account_unique_id="author-a"))
        current_account = {"account_id": "account-new", "platform": "douyin", "user_id": "author-a"}
        self.service._find_account = lambda account_id, platform: current_account
        self.service.save_ai_profile(
            account_id="account-new",
            video_id="video-a",
            profile={"summary": "商品", "facts": ["事实"], "approval_status": "ready"},
        )
        self.service._comment_ai_service.analyze_comment = AsyncMock(
            return_value={
                "decision": "manual_review",
                "intent": "usage_question",
                "confidence": 0.8,
                "reply": "请以作品内容为准。",
                "risk_flags": [],
                "facts_used": ["事实"],
                "reason": "基于已确认画像",
                "model_name": "text-model",
            }
        )
        self.service._find_account_for_comment = lambda comment, platform: current_account

        result = await self.service.analyze_comment_with_ai(stored["id"])

        self.assertEqual(result["comment"]["ai_status"], "manual_review")
        self.service._comment_ai_service.analyze_comment.assert_awaited_once()

    def test_get_profile_resolves_confirmed_profile_after_account_rebind(self):
        self.service._upsert_comment(self._comment(account_id="account-old", account_unique_id="author-a"))
        current_account = {"account_id": "account-new", "platform": "douyin", "user_id": "author-a"}
        self.service._comment_ai_service.save_profile(
            platform="douyin",
            account_id="account-old",
            video_id="video-a",
            profile={"summary": "旧画像", "facts": [], "approval_status": "review"},
        )
        self.service._comment_ai_service.save_profile(
            platform="douyin",
            account_id="account-new",
            video_id="video-a",
            profile={"summary": "商品", "facts": ["事实"], "approval_status": "ready"},
        )
        with patch(
            "fastapi_app.services.comment_reply_service.cookie_manager.get_account_by_user_id",
            return_value=current_account,
        ):
            profile = self.service.get_ai_profile(account_id="account-old", video_id="video-a")

        self.assertIsNotNone(profile)
        self.assertEqual(profile["approval_status"], "ready")

    def test_list_comments_repairs_stale_profile_gate_after_account_rebind(self):
        stored = self.service._upsert_comment(
            self._comment(account_id="account-old", account_unique_id="author-a")
        )
        self.service._update_ai_result(
            stored["id"],
            ai_status="profile_required",
            payload={
                "decision": "manual_review",
                "intent": "profile_required",
                "confidence": 0.0,
                "reply": "",
                "risk_flags": ["profile_not_ready"],
                "facts_used": [],
                "reason": "作品商品画像尚未确认，不能自动回复",
                "model_name": None,
            },
        )
        current_account = {
            "account_id": "account-new",
            "platform": "douyin",
            "user_id": "author-a",
        }
        self.service._find_account = lambda account_id, platform: current_account
        self.service._list_platform_accounts = lambda platform: [current_account]
        self.service._comment_ai_service.save_profile(
            platform="douyin",
            account_id="account-new",
            video_id="video-a",
            profile={"summary": "商品", "facts": ["事实"], "approval_status": "ready"},
        )

        with patch(
            "fastapi_app.services.comment_reply_service.cookie_manager.get_account_by_user_id",
            return_value=current_account,
        ):
            listed = self.service.list_comments(platform="douyin", limit=20)

        refreshed = next(item for item in listed["items"] if item["id"] == stored["id"])
        self.assertEqual(refreshed["ai_status"], "not_analyzed")
        self.assertIsNone(refreshed["ai_reason"])
        self.assertEqual(self.service.get_comment(stored["id"])["ai_status"], "not_analyzed")

    async def test_first_level_ai_reply_is_queued_and_sent(self):
        stored = self.service._upsert_comment(self._comment())
        account = {"account_id": "account-a", "platform": "douyin", "user_id": "author-a"}
        self.service._find_account = lambda account_id, platform: account
        self.service.save_ai_profile(
            account_id="account-a",
            video_id="video-a",
            profile={"summary": "商品", "facts": ["事实"], "approval_status": "ready", "confidence": 0.9},
        )
        self.service._comment_ai_service.analyze_comment = AsyncMock(
            return_value={
                "decision": "auto_reply",
                "intent": "usage_question",
                "confidence": 0.95,
                "reply": "可以按照视频中的步骤使用。",
                "risk_flags": [],
                "facts_used": ["事实"],
                "reason": "基于已确认事实",
                "model_name": "test-model",
            }
        )
        self.service._send_douyin_reply = AsyncMock(
            return_value={"provider": "test", "http_status": 200, "status_code": 0}
        )
        self.service._find_account_for_comment = lambda comment, platform: account

        analyzed = await self.service.analyze_comment_with_ai(stored["id"], queue_for_send=True)
        execution = await self.service.process_ai_reply_jobs(account_id="account-a", limit=1)
        comment = self.service.get_comment(stored["id"])

        self.assertTrue(analyzed["queued"])
        self.assertEqual(execution, {"processed": 1, "sent": 1, "failed": 0})
        self.assertEqual(comment["status"], "replied")
        self.assertEqual(comment["ai_status"], "sent")
        self.service._send_douyin_reply.assert_awaited_once()

    async def test_secondary_comment_cannot_be_queued_or_replied(self):
        stored = self.service._upsert_comment(self._comment(comment_level=2, parent_comment_id="root-a"))

        with self.assertRaisesRegex(ValueError, "仅一级评论"):
            self.service.enqueue_ai_reply(stored["id"], "不应发送")
        with self.assertRaisesRegex(ValueError, "仅支持回复作品下的一级评论"):
            await self.service.reply_to_comment(stored["id"], reply_text="不应发送", send=True)

    async def test_secondary_comment_does_not_trigger_legacy_auto_reply(self):
        self.service._match_delete_rule = lambda *args, **kwargs: None
        self.service._match_rule = lambda *args, **kwargs: {"id": 1, "auto_reply": True}
        self.service._render_reply = lambda *args, **kwargs: "不应自动发送"
        self.service.reply_to_comment = AsyncMock(side_effect=AssertionError("secondary comment must not send"))

        saved, replied, deleted = await self.service._save_synced_douyin_comment(
            self._comment(comment_level=2, parent_comment_id="root-a"),
            auto_reply=True,
            ai_reply=False,
        )

        self.assertEqual(saved["comment_level"], 2)
        self.assertEqual(replied, 0)
        self.assertEqual(deleted, 0)
        self.service.reply_to_comment.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
