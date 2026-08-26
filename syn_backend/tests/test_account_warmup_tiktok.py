import importlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from myUtils.device_fingerprint import DeviceFingerprint


warmup = importlib.import_module("fastapi_app.api.v1.account_warmup.router")


class TikTokWarmupTests(unittest.TestCase):
    def test_cloudflare_trace_public_ip_is_parsed(self):
        trace = "fl=123\nh=www.cloudflare.com\nip=203.0.113.8\nts=1"
        self.assertEqual(warmup._extract_public_ip(trace), "203.0.113.8")
        self.assertEqual(
            warmup._extract_public_ip("fl=123 h=www.cloudflare.com ip=203.0.113.9 ts=1"),
            "203.0.113.9",
        )

    def test_tiktok_is_registered_with_independent_stage_rules(self):
        self.assertIn("tiktok", warmup.SUPPORTED_WARMUP_PLATFORMS)
        self.assertTrue(warmup.PLATFORM_SEARCH_URLS["tiktok"].startswith("https://www.tiktok.com/"))

        first_stage = warmup.DEFAULT_RULES["rule_sets"]["tiktok_1_3"]
        second_stage = warmup.DEFAULT_RULES["rule_sets"]["tiktok_4_7"]
        self.assertIsNot(first_stage, second_stage)
        self.assertEqual(first_stage["timing"]["video_min_seconds"], 15)
        self.assertEqual(first_stage["timing"]["video_max_seconds"], 25)
        self.assertEqual(first_stage["timing"]["qualified_watch_seconds"], 5)
        self.assertIs(first_stage["suggestions"]["like"], True)
        self.assertIs(first_stage["suggestions"]["follow"], True)

        douyin_actions = warmup.DEFAULT_RULES["rule_sets"]["douyin_1_3"]["suggestions"]
        self.assertEqual(first_stage["suggestions"], douyin_actions)

    def test_tiktok_view_signature_is_counted_once(self):
        updates = []
        counts = {}
        seen_signatures = set()

        with patch.object(
            warmup,
            "_update_record_fields",
            side_effect=lambda record_id, **fields: updates.append((record_id, fields)),
        ):
            self.assertTrue(
                warmup._record_tiktok_view_signature(
                    "record-1",
                    counts,
                    seen_signatures,
                    "video:123",
                    content_note="counted",
                    playback={"duration": 20, "current_time": 6},
                )
            )
            self.assertFalse(
                warmup._record_tiktok_view_signature(
                    "record-1",
                    counts,
                    seen_signatures,
                    "video:123",
                    content_note="duplicate",
                )
            )

        self.assertEqual(counts, {"view": 1})
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0][1]["action_counts"], {"view": 1})


class TikTokWarmupActionTests(unittest.IsolatedAsyncioTestCase):
    async def test_douyin_uses_stable_context_fingerprint_without_init_scripts(self):
        context_factory = AsyncMock(
            return_value=("browser", "context", {"device_id": "device-douyin"}, {})
        )

        with (
            patch.object(warmup, "_build_warmup_launch_kwargs", return_value={}),
            patch.object(warmup, "create_context_with_policy", new=context_factory),
            patch.object(warmup, "_update_record_fields"),
        ):
            await warmup._create_warmup_browser_context(
                object(),
                platform="douyin",
                account={"account_id": "account-1", "user_id": "user-1"},
                storage_state={"cookies": []},
                record_id="record-1",
            )

        call_kwargs = context_factory.await_args.kwargs
        self.assertEqual(call_kwargs["account_id"], "account-1")
        self.assertTrue(call_kwargs["require_fingerprint"])
        self.assertFalse(call_kwargs["enable_fingerprint_init_script"])
        self.assertFalse(call_kwargs["enable_stealth_init_script"])

    async def test_non_tiktok_platform_uses_bound_proxy_when_account_has_ip_binding(self):
        bound_ip = SimpleNamespace(
            id="ip-1",
            protocol="socks5",
            ip="127.0.0.2",
            port=1080,
            username="proxy-user",
            password="proxy-pass",
            status="available",
        )
        service = MagicMock()
        service.get_ip_for_account.return_value = bound_ip
        service.get_playwright_proxy_config.return_value = {
            "server": "socks5://127.0.0.2:1080",
            "username": "proxy-user",
            "password": "proxy-pass",
        }
        context_factory = AsyncMock(
            return_value=("browser", "context", {"device_id": "device-1"}, {})
        )

        with (
            patch.object(warmup, "get_ip_pool_service", return_value=service),
            patch.object(warmup, "_build_warmup_launch_kwargs", return_value={"args": ["--no-sandbox"]}),
            patch.object(warmup, "create_context_with_policy", new=context_factory),
            patch.object(warmup, "_update_record_fields"),
        ):
            result = await warmup._create_warmup_browser_context(
                object(),
                platform="douyin",
                account={"account_id": "account-1", "user_id": "user-1"},
                storage_state={"cookies": []},
                record_id="record-1",
            )

        self.assertEqual(result[3]["mode"], "bound_proxy")
        call_kwargs = context_factory.await_args.kwargs
        self.assertEqual(call_kwargs["launch_kwargs"]["proxy"]["server"], "socks5://127.0.0.2:1080")
        self.assertFalse(call_kwargs["disable_proxy"])
        self.assertTrue(call_kwargs["ignore_policy_proxy"])

    async def test_douyin_without_user_id_never_falls_back_to_anonymous_context(self):
        context_factory = AsyncMock()

        with (
            patch.object(warmup, "create_context_with_policy", new=context_factory),
            patch.object(warmup, "_update_record_fields"),
        ):
            with self.assertRaisesRegex(RuntimeError, "缺少用户标识"):
                await warmup._create_warmup_browser_context(
                    object(),
                    platform="douyin",
                    account={"account_id": "account-1", "user_id": ""},
                    storage_state={"cookies": []},
                    record_id="record-1",
                )

        context_factory.assert_not_awaited()

    async def test_bound_proxy_is_passed_to_browser_with_account_fingerprint(self):
        bound_ip = SimpleNamespace(
            id="ip-1",
            protocol="socks5",
            ip="127.0.0.2",
            port=1080,
            username="proxy-user",
            password="proxy-pass",
            status="available",
        )
        service = MagicMock()
        service.get_ip_for_account.return_value = bound_ip
        service.get_playwright_proxy_config.return_value = {
            "server": "socks5://127.0.0.2:1080",
            "username": "proxy-user",
            "password": "proxy-pass",
        }
        context_factory = AsyncMock(
            return_value=("browser", "context", {"device_id": "device-1"}, {})
        )

        with (
            patch.object(warmup, "get_ip_pool_service", return_value=service),
            patch.object(warmup, "_build_warmup_launch_kwargs", return_value={"args": ["--no-sandbox"]}),
            patch.object(warmup, "create_context_with_policy", new=context_factory),
            patch.object(warmup, "_update_record_fields"),
        ):
            result = await warmup._create_warmup_browser_context(
                object(),
                platform="tiktok",
                account={"account_id": "account-1", "user_id": "user-1"},
                storage_state={"cookies": []},
                record_id="record-1",
            )

        self.assertEqual(result[3]["mode"], "bound_proxy")
        call_kwargs = context_factory.await_args.kwargs
        self.assertEqual(call_kwargs["account_id"], "account-1")
        self.assertEqual(
            call_kwargs["launch_kwargs"]["proxy"]["server"],
            "socks5://127.0.0.2:1080",
        )
        self.assertFalse(call_kwargs["disable_proxy"])
        self.assertTrue(call_kwargs["ignore_policy_proxy"])
        self.assertFalse(call_kwargs["enable_fingerprint_init_script"])
        self.assertFalse(call_kwargs["enable_stealth_init_script"])
        self.assertEqual(
            call_kwargs["context_option_overrides"],
            warmup._visible_warmup_context_options(),
        )

    def test_visible_warmup_viewport_fits_current_screen(self):
        options = warmup._visible_warmup_context_options()
        self.assertGreaterEqual(options["viewport"]["width"], 1024)
        self.assertGreaterEqual(options["viewport"]["height"], 620)
        self.assertLessEqual(options["viewport"]["width"], options["screen"]["width"])
        self.assertLess(options["viewport"]["height"], options["screen"]["height"])

    async def test_explicit_direct_binding_disables_all_proxy_sources(self):
        bound_ip = SimpleNamespace(
            id="direct-1",
            protocol="direct",
            ip="127.0.0.1",
            port=0,
            status="available",
        )
        service = MagicMock()
        service.get_ip_for_account.return_value = bound_ip
        context_factory = AsyncMock(
            return_value=("browser", "context", {"device_id": "device-1"}, {})
        )

        with (
            patch.object(warmup, "get_ip_pool_service", return_value=service),
            patch.object(warmup, "_build_warmup_launch_kwargs", return_value={"args": ["--no-sandbox"]}),
            patch.object(warmup, "create_context_with_policy", new=context_factory),
            patch.object(warmup, "_update_record_fields"),
        ):
            result = await warmup._create_warmup_browser_context(
                object(),
                platform="tiktok",
                account={"account_id": "account-1", "user_id": "user-1"},
                storage_state={"cookies": []},
                record_id="record-1",
            )

        self.assertEqual(result[3]["mode"], "bound_direct")
        call_kwargs = context_factory.await_args.kwargs
        self.assertNotIn("proxy", call_kwargs["launch_kwargs"])
        self.assertTrue(call_kwargs["disable_proxy"])
        self.assertTrue(call_kwargs["ignore_policy_proxy"])

    async def test_bound_proxy_launch_failure_never_retries_without_proxy(self):
        bound_ip = SimpleNamespace(
            id="ip-1",
            protocol="http",
            ip="127.0.0.2",
            port=8080,
            username=None,
            password=None,
            status="available",
        )
        service = MagicMock()
        service.get_ip_for_account.return_value = bound_ip
        service.get_playwright_proxy_config.return_value = {"server": "http://127.0.0.2:8080"}
        context_factory = AsyncMock(side_effect=RuntimeError("proxy connect failed"))

        with (
            patch.object(warmup, "get_ip_pool_service", return_value=service),
            patch.object(warmup, "_build_warmup_launch_kwargs", return_value={}),
            patch.object(warmup, "create_context_with_policy", new=context_factory),
            patch.object(warmup, "_update_record_fields"),
        ):
            with self.assertRaisesRegex(RuntimeError, "proxy connect failed"):
                await warmup._create_warmup_browser_context(
                    object(),
                    platform="tiktok",
                    account={"account_id": "account-1", "user_id": "user-1"},
                    storage_state={"cookies": []},
                    record_id="record-1",
                )

        self.assertEqual(context_factory.await_count, 1)
        self.assertIn("proxy", context_factory.await_args.kwargs["launch_kwargs"])

    async def test_bound_proxy_outbound_verification_failure_blocks_task(self):
        check_page = MagicMock()
        check_page.goto = AsyncMock(side_effect=RuntimeError("network unavailable"))
        check_page.close = AsyncMock()
        verification_context = MagicMock()
        verification_context.new_page = AsyncMock(return_value=check_page)
        verification_context.close = AsyncMock()
        browser = MagicMock()
        browser.new_context = AsyncMock(return_value=verification_context)

        ip_service = MagicMock()
        with patch.object(warmup, "get_ip_pool_service", return_value=ip_service):
            with self.assertRaisesRegex(RuntimeError, "绑定IP已失效.*不会改用本机直连"):
                await warmup._verify_tiktok_browser_outbound_ip(
                    browser,
                    {"mode": "bound_proxy", "ip_id": "ip-1"},
                    "record-1",
                )

        ip_service.mark_ip_failed.assert_called_once()
        self.assertEqual(ip_service.mark_ip_failed.call_args.args[0], "ip-1")

        self.assertEqual(check_page.goto.await_count, 3)
        self.assertEqual(verification_context.new_page.await_count, 3)
        verification_context.close.assert_awaited_once()

    async def test_douyin_creator_entry_falls_back_to_search_when_creator_is_closed(self):
        page = MagicMock()
        page.url = "about:blank"
        page.goto = AsyncMock(
            side_effect=[
                RuntimeError("net::ERR_CONNECTION_CLOSED"),
                RuntimeError("net::ERR_CONNECTION_CLOSED"),
                None,
            ]
        )
        page.wait_for_timeout = AsyncMock()

        with patch.object(warmup, "_update_record_fields") as update_record:
            result = await warmup._enter_douyin_from_creator(
                object(),
                page,
                "育儿科普",
                record_id="record-1",
            )

        self.assertIs(result, page)
        self.assertEqual(page.goto.await_count, 3)
        update_record.assert_any_call("record-1", content_note="创作者中心入口不可用，正在回退到抖音主站搜索入口")

    async def test_restricted_tiktok_video_is_skipped_without_waiting(self):
        page = MagicMock()
        page.wait_for_timeout = AsyncMock()

        with (
            patch.object(
                warmup,
                "_tiktok_web_playback_restriction_reason",
                new=AsyncMock(return_value="在 TikTok 应用中观看 TikTok Shop 视频"),
            ),
            patch.object(warmup, "_update_record_fields") as update_record,
        ):
            result = await warmup._watch_tiktok_with_view_tracking(
                page,
                seconds=25,
                record_id="record-1",
                counts={},
                seen_signatures=set(),
                qualified_watch_seconds=5,
                keyword="children",
            )

        self.assertEqual(result, -1)
        page.wait_for_timeout.assert_not_awaited()
        self.assertIn("直接跳过", update_record.call_args.kwargs["content_note"])

    async def test_stalled_tiktok_video_is_skipped_before_full_watch_window(self):
        page = MagicMock()
        page.wait_for_timeout = AsyncMock()

        with (
            patch.object(
                warmup,
                "_tiktok_web_playback_restriction_reason",
                new=AsyncMock(return_value=""),
            ),
            patch.object(warmup, "_tiktok_video_signature", new=AsyncMock(return_value="video:123")),
            patch.object(
                warmup,
                "_tiktok_video_playback_info",
                new=AsyncMock(return_value={"current_time": 0, "duration": 0, "paused": True, "src": ""}),
            ),
            patch.object(warmup, "_update_record_fields") as update_record,
        ):
            result = await warmup._watch_tiktok_with_view_tracking(
                page,
                seconds=25,
                record_id="record-1",
                counts={},
                seen_signatures=set(),
                qualified_watch_seconds=5,
                keyword="children",
            )

        self.assertEqual(result, -1)
        self.assertEqual(page.wait_for_timeout.await_count, 4)
        self.assertIn("连续4秒", update_record.call_args.kwargs["content_note"])

    async def test_advancing_tiktok_video_keeps_the_detail_page_open(self):
        page = MagicMock()
        page.url = "https://www.tiktok.com/@creator/video/123"
        target = MagicMock()
        target.count = AsyncMock(return_value=1)
        target.is_visible = AsyncMock(return_value=True)
        target.click = AsyncMock()
        page.locator.return_value.first = target

        with (
            patch.object(
                warmup,
                "_tiktok_video_signature",
                new=AsyncMock(side_effect=["video:123", "video:456"]),
            ),
            patch.object(warmup, "_is_tiktok_video_page", new=AsyncMock(return_value=True)),
            patch.object(warmup, "_human_delay", new=AsyncMock()),
            patch.object(warmup, "_close_tiktok_comment_panel", new=AsyncMock()) as close_panel,
        ):
            advanced = await warmup._advance_tiktok_video(page)

        self.assertTrue(advanced)
        target.click.assert_awaited_once()
        close_panel.assert_not_awaited()

    async def test_tiktok_search_result_is_opened_with_a_real_click(self):
        page = MagicMock()
        page.url = "https://www.tiktok.com/search?q=children"
        page.evaluate = AsyncMock(
            return_value=[
                {
                    "index": 0,
                    "url": "https://www.tiktok.com/@creator/video/123",
                }
            ]
        )
        target = MagicMock()
        target.scroll_into_view_if_needed = AsyncMock()
        target.bounding_box = AsyncMock(return_value={"x": 100, "y": 120, "width": 180, "height": 240})
        page.locator.return_value.nth.return_value = target
        page.mouse.move = AsyncMock()

        async def click_result(*args, **kwargs):
            page.url = "https://www.tiktok.com/@creator/video/123?q=children"

        page.mouse.click = AsyncMock(side_effect=click_result)
        page.wait_for_timeout = AsyncMock()

        with (
            patch.object(warmup, "_human_delay", new=AsyncMock()),
            patch.object(warmup, "_is_tiktok_video_page", new=AsyncMock(return_value=True)),
            patch.object(warmup, "_goto_with_retry", new=AsyncMock()) as direct_navigation,
            patch.object(warmup, "_update_record_fields"),
        ):
            opened = await warmup._open_tiktok_video_from_search(page, record_id="record-1")

        self.assertTrue(opened)
        page.mouse.click.assert_awaited_once()
        direct_navigation.assert_not_awaited()

    async def test_confirmed_tiktok_actions_are_persisted(self):
        rules = {
            "active_stage": "1_3",
            "copy_library": {"comment_templates": ["Useful post"]},
            "rule_sets": {
                "tiktok_1_3": {
                    "suggestions": {
                        "like": True,
                        "favorite": True,
                        "follow": True,
                        "comment": True,
                        "browse_comment": True,
                    },
                    "probabilities": {
                        "like": 1,
                        "favorite": 1,
                        "follow": 1,
                        "comment": 1,
                        "browse_comment": 1,
                    },
                }
            },
        }
        counts = {}

        with (
            patch.object(warmup, "_should_act", return_value=True),
            patch.object(warmup, "_click_tiktok_action", new=AsyncMock(return_value=True)),
            patch.object(warmup, "_send_tiktok_comment", new=AsyncMock(return_value=True)),
            patch.object(warmup, "_browse_tiktok_comments", new=AsyncMock(return_value=True)) as browse,
            patch.object(warmup, "_persist_action_counts") as persist,
        ):
            await warmup._assist_tiktok_actions(object(), rules, counts, record_id="record-1")

        self.assertEqual(counts, {"like": 1, "favorite": 1, "follow": 1, "comment": 1})
        self.assertEqual(persist.call_count, 4)
        browse.assert_not_awaited()

    async def test_failed_tiktok_actions_do_not_change_counts(self):
        rules = {
            "active_stage": "1_3",
            "copy_library": {"comment_templates": ["Useful post"]},
            "rule_sets": {
                "tiktok_1_3": {
                    "suggestions": {
                        "like": True,
                        "favorite": True,
                        "follow": True,
                        "comment": True,
                        "browse_comment": False,
                    },
                    "probabilities": {
                        "like": 1,
                        "favorite": 1,
                        "follow": 1,
                        "comment": 1,
                    },
                }
            },
        }
        counts = {}

        with (
            patch.object(warmup, "_should_act", return_value=True),
            patch.object(warmup, "_click_tiktok_action", new=AsyncMock(return_value=False)),
            patch.object(warmup, "_send_tiktok_comment", new=AsyncMock(return_value=False)),
            patch.object(warmup, "_persist_action_counts") as persist,
        ):
            await warmup._assist_tiktok_actions(object(), rules, counts, record_id="record-1")

        self.assertEqual(counts, {})
        persist.assert_not_called()


class TikTokFingerprintTests(unittest.TestCase):
    def test_same_account_is_stable_and_different_accounts_are_isolated(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = DeviceFingerprint(Path(temp_dir))
            first = manager.get_or_create_fingerprint(
                account_id="account-1",
                user_id="user-1",
                platform="tiktok",
            )
            repeated = manager.get_or_create_fingerprint(
                account_id="account-1",
                user_id="user-1",
                platform="tiktok",
            )
            other = manager.get_or_create_fingerprint(
                account_id="account-2",
                user_id="user-2",
                platform="tiktok",
            )

        self.assertEqual(first["device_id"], repeated["device_id"])
        self.assertNotEqual(first["device_id"], other["device_id"])


if __name__ == "__main__":
    unittest.main()
