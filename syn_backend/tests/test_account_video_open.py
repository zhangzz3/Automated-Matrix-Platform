import unittest
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

from fastapi_app.api.v1.accounts.router import (
    OpenAccountVideoRequest,
    _build_account_video_url,
    _build_tiktok_video_url,
    _has_platform_auth_cookie,
    _has_tiktok_auth_cookie,
    open_creator_center as account_open_creator_center,
    open_account_video,
)
from fastapi_app.core.exceptions import BadRequestException
from myUtils.playwright_context_factory import _proxy_free_env
from playwright_worker.client import PlaywrightWorkerClient, PlaywrightWorkerResponseError
from playwright_worker.worker import (
    OpenCreatorCenterRequest,
    _classify_account_video_state,
    _classify_bilibili_creator_login_state,
    _classify_creator_login_state,
    _classify_douyin_creator_login_state,
    _classify_tiktok_login_state,
    _extract_public_ip,
    _normalize_bilibili_storage_state,
    open_creator_center as worker_open_creator_center,
)


class TikTokVideoUrlTests(unittest.TestCase):
    def test_proxy_free_browser_env_does_not_mutate_worker_env(self):
        source = {
            "HTTP_PROXY": "http://proxy.invalid:8080",
            "https_proxy": "http://proxy.invalid:8080",
            "ALL_PROXY": "socks5://proxy.invalid:1080",
            "PATH": "test-path",
        }

        result = _proxy_free_env(source)

        self.assertEqual(result, {"PATH": "test-path"})
        self.assertIn("HTTP_PROXY", source)
        self.assertIn("https_proxy", source)
        self.assertIn("ALL_PROXY", source)

    def test_keeps_public_tiktok_video_url(self):
        url = "https://www.tiktok.com/@creator/video/123456"

        result = _build_tiktok_video_url({"user_id": "@creator"}, "123456", url)

        self.assertEqual(result, url)

    def test_rebuilds_studio_url_as_public_video_url(self):
        result = _build_tiktok_video_url(
            {"user_id": "@creator"},
            "123456",
            "https://www.tiktok.com/tiktokstudio/content",
        )

        self.assertEqual(result, "https://www.tiktok.com/@creator/video/123456")

    def test_builds_public_url_when_video_url_is_missing(self):
        result = _build_tiktok_video_url(
            {"user_id": "@creator"},
            "123456",
            "",
        )

        self.assertEqual(result, "https://www.tiktok.com/@creator/video/123456")

    def test_rejects_video_id_when_account_handle_is_missing(self):
        with self.assertRaises(BadRequestException):
            _build_tiktok_video_url({}, "123456", "")

    def test_rejects_record_without_video_url_or_video_id(self):
        with self.assertRaises(BadRequestException):
            _build_tiktok_video_url({"user_id": "@creator"}, "", "")

    def test_rejects_non_tiktok_url(self):
        with self.assertRaises(BadRequestException):
            _build_tiktok_video_url({}, "123456", "https://example.com/video/123456")

    def test_rejects_insecure_tiktok_url(self):
        with self.assertRaises(BadRequestException):
            _build_tiktok_video_url({}, "123456", "http://www.tiktok.com/@creator/video/123456")

    def test_requires_unexpired_tiktok_auth_cookie(self):
        self.assertTrue(_has_tiktok_auth_cookie({
            "cookies": [{
                "name": "sessionid",
                "value": "test",
                "domain": ".tiktok.com",
                "expires": -1,
            }]
        }))
        self.assertFalse(_has_tiktok_auth_cookie({
            "cookies": [{
                "name": "sessionid",
                "value": "test",
                "domain": ".tiktok.com",
                "expires": 1,
            }]
        }))

    def test_builds_video_urls_for_every_analytics_platform(self):
        cases = (
            ("douyin", "123456", "https://www.douyin.com/video/123456"),
            ("kuaishou", "photo_123", "https://cp.kuaishou.com/statistics/work/photo_123"),
            ("xiaohongshu", "note_123", "https://www.xiaohongshu.com/explore/note_123"),
            ("bilibili", "BV1TEST123", "https://www.bilibili.com/video/BV1TEST123"),
            ("channels", "channels_123", "https://channels.weixin.qq.com/platform/post/list"),
        )
        for platform, video_id, expected in cases:
            with self.subTest(platform=platform):
                self.assertEqual(_build_account_video_url(platform, {}, video_id, ""), expected)

    def test_keeps_trusted_platform_video_urls(self):
        cases = (
            ("douyin", "https://www.douyin.com/video/123456"),
            ("kuaishou", "https://cp.kuaishou.com/statistics/work/photo_123"),
            ("kuaishou", "https://cp.kuaishou.com/statistics/article/detail/photo_123"),
            ("xiaohongshu", "https://www.xiaohongshu.com/explore/note_123"),
            ("bilibili", "https://www.bilibili.com/video/BV1TEST123"),
            ("channels", "https://channels.weixin.qq.com/platform/post/list"),
        )
        for platform, url in cases:
            with self.subTest(platform=platform):
                self.assertEqual(_build_account_video_url(platform, {}, "", url), url)

    def test_rejects_cross_platform_video_url(self):
        with self.assertRaises(BadRequestException):
            _build_account_video_url("douyin", {}, "", "https://www.bilibili.com/video/BV1TEST123")

    def test_requires_each_platform_auth_cookie(self):
        cases = (
            ("douyin", "sessionid", ".douyin.com"),
            ("kuaishou", "passToken", ".kuaishou.com"),
            ("xiaohongshu", "web_session", ".xiaohongshu.com"),
            ("bilibili", "SESSDATA", ".bilibili.com"),
            ("channels", "sessionid", "channels.weixin.qq.com"),
            ("tiktok", "sessionid", ".tiktok.com"),
        )
        for platform, name, domain in cases:
            with self.subTest(platform=platform):
                self.assertTrue(_has_platform_auth_cookie({
                    "cookies": [{"name": name, "value": "test", "domain": domain, "expires": -1}]
                }, platform))

    def test_rejects_platform_auth_cookie_from_lookalike_domain(self):
        self.assertFalse(_has_platform_auth_cookie({
            "cookies": [{
                "name": "SESSDATA",
                "value": "test",
                "domain": "bilibili.com.example.org",
                "expires": -1,
            }]
        }, "bilibili"))

    def test_rejects_auth_cookie_from_lookalike_domain(self):
        self.assertFalse(_has_tiktok_auth_cookie({
            "cookies": [{
                "name": "sessionid",
                "value": "test",
                "domain": "tiktok.com.example.org",
                "expires": -1,
            }]
        }))


class PlaywrightWorkerClientVideoOpenTests(unittest.IsolatedAsyncioTestCase):
    def test_extracts_cloudflare_outbound_ip(self):
        self.assertEqual(
            _extract_public_ip("fl=123 h=www.cloudflare.com ip=203.0.113.8 ts=1"),
            "203.0.113.8",
        )

    async def test_rejects_tiktok_page_without_auth_cookie(self):
        page = SimpleNamespace(
            url="https://www.tiktok.com/@creator/video/123456",
            evaluate=AsyncMock(return_value={"profile": True, "login_button": False, "login_form": False}),
        )
        context = SimpleNamespace(cookies=AsyncMock(return_value=[]))

        state, _ = await _classify_tiktok_login_state(
            page,
            context,
            page.url,
            200,
        )

        self.assertEqual(state, "session_expired")

    async def test_confirms_tiktok_logged_in_video_page(self):
        page = SimpleNamespace(
            url="https://www.tiktok.com/@creator/video/123456",
            evaluate=AsyncMock(return_value={"profile": True, "login_button": False, "login_form": False}),
        )
        context = SimpleNamespace(cookies=AsyncMock(return_value=[{
            "name": "sessionid",
            "value": "test",
            "domain": ".tiktok.com",
        }]))

        state, _ = await _classify_tiktok_login_state(
            page,
            context,
            page.url,
            200,
        )

        self.assertEqual(state, "logged_in")

    async def test_confirms_logged_in_tiktok_studio_page(self):
        page = SimpleNamespace(
            url="https://www.tiktok.com/tiktokstudio/content",
            evaluate=AsyncMock(return_value={
                "profile": False,
                "studio": True,
                "login_button": False,
                "login_form": False,
            }),
        )
        context = SimpleNamespace(cookies=AsyncMock(return_value=[{
            "name": "sessionid",
            "value": "test",
            "domain": ".tiktok.com",
        }]))

        state, _ = await _classify_tiktok_login_state(page, context, page.url, 200)

        self.assertEqual(state, "logged_in")

    async def test_creator_login_modal_marks_kuaishou_session_expired(self):
        page = SimpleNamespace(
            url="https://cp.kuaishou.com/profile",
            evaluate=AsyncMock(return_value={
                "login": True,
                "verification": False,
                "logged_in": False,
                "body_length": 100,
            }),
        )
        context = SimpleNamespace(cookies=AsyncMock(return_value=[{
            "name": "passToken",
            "value": "stale-cookie",
            "domain": ".kuaishou.com",
            "expires": -1,
        }]))

        state, _ = await _classify_creator_login_state(
            "kuaishou", page, context, page.url, 200
        )

        self.assertEqual(state, "session_expired")

    async def test_bilibili_navigation_api_confirms_logged_in(self):
        page = SimpleNamespace(
            url="https://member.bilibili.com/platform/home",
            evaluate=AsyncMock(return_value={
                "http_status": 200,
                "body": {"code": 0, "data": {"isLogin": True}},
            }),
        )
        context = SimpleNamespace(cookies=AsyncMock(return_value=[{
            "name": "SESSDATA",
            "value": "test",
            "domain": ".bilibili.com",
            "expires": -1,
        }]))

        state, _ = await _classify_bilibili_creator_login_state(page, context, 200)

        self.assertEqual(state, "logged_in")

    async def test_bilibili_biliup_cookie_state_is_normalized_for_playwright(self):
        storage_state = _normalize_bilibili_storage_state({
            "cookie_info": {
                "cookies": [
                    {"name": "SESSDATA", "value": "active-session"},
                    {"name": "DedeUserID", "value": "100000001"},
                ]
            },
            "token_info": {"user_id": "100000001"},
        })

        self.assertEqual(storage_state["origins"], [])
        self.assertEqual(
            [(cookie["name"], cookie["domain"], cookie["path"])
            for cookie in storage_state["cookies"]],
            [
                ("SESSDATA", ".bilibili.com", "/"),
                ("DedeUserID", ".bilibili.com", "/"),
            ],
        )

    async def test_bilibili_navigation_api_marks_expired_session(self):
        page = SimpleNamespace(
            url="https://member.bilibili.com/platform/home",
            evaluate=AsyncMock(return_value={
                "http_status": 200,
                "body": {"code": -101, "data": {"isLogin": False}},
            }),
        )
        context = SimpleNamespace(cookies=AsyncMock(return_value=[{
            "name": "SESSDATA",
            "value": "stale-cookie",
            "domain": ".bilibili.com",
            "expires": -1,
        }]))

        state, _ = await _classify_bilibili_creator_login_state(page, context, 200)

        self.assertEqual(state, "session_expired")

    async def test_creator_requires_positive_login_marker(self):
        page = SimpleNamespace(
            url="https://creator.xiaohongshu.com/new/home",
            evaluate=AsyncMock(return_value={
                "login": False,
                "verification": False,
                "logged_in": False,
                "body_length": 100,
            }),
            wait_for_timeout=AsyncMock(),
        )
        context = SimpleNamespace(cookies=AsyncMock(return_value=[{
            "name": "web_session",
            "value": "test",
            "domain": ".xiaohongshu.com",
            "expires": -1,
        }]))

        state, _ = await _classify_creator_login_state(
            "xiaohongshu", page, context, page.url, 200
        )

        self.assertEqual(state, "error")

    async def test_douyin_creator_api_rejection_marks_session_expired(self):
        page = SimpleNamespace(
            url="https://creator.douyin.com/creator-micro/home",
            evaluate=AsyncMock(return_value={
                "http_status": 200,
                "body": {"status_code": 8, "status_msg": "用户未登录"},
            }),
        )

        state, reason = await _classify_douyin_creator_login_state(page)

        self.assertEqual(state, "session_expired")
        self.assertIn("用户未登录", reason)

    async def test_douyin_creator_api_success_marks_logged_in(self):
        page = SimpleNamespace(
            url="https://creator.douyin.com/creator-micro/home",
            evaluate=AsyncMock(return_value={
                "http_status": 200,
                "body": {"status_code": 0, "data": {"aweme_list": []}},
            }),
        )

        state, _ = await _classify_douyin_creator_login_state(page)

        self.assertEqual(state, "logged_in")

    async def test_forwards_proxy_and_tiktok_script_policy(self):
        response = SimpleNamespace(
            status_code=200,
            json=lambda: {"success": True, "data": {"session_id": "creator-test"}},
            text="",
        )
        http_client = SimpleNamespace(post=AsyncMock(return_value=response))
        client = PlaywrightWorkerClient.__new__(PlaywrightWorkerClient)
        client.worker_url = "http://127.0.0.1:7001"
        client.client = http_client

        result = await client.open_creator_center(
            platform="tiktok",
            storage_state={"cookies": [{"name": "sessionid", "value": "test"}]},
            account_id="account-test",
            url="https://www.tiktok.com/@creator/video/123456",
            proxy={"server": "socks5://127.0.0.1:1080"},
            enable_fingerprint_init_script=False,
            enable_stealth_init_script=False,
            verify_outbound_ip=True,
            expected_outbound_ip="203.0.113.8",
            validate_account_video=True,
        )

        self.assertEqual(result["session_id"], "creator-test")
        payload = http_client.post.await_args.kwargs["json"]
        self.assertEqual(payload["account_id"], "account-test")
        self.assertEqual(payload["proxy"]["server"], "socks5://127.0.0.1:1080")
        self.assertFalse(payload["disable_proxy"])
        self.assertFalse(payload["enable_fingerprint_init_script"])
        self.assertFalse(payload["enable_stealth_init_script"])
        self.assertTrue(payload["verify_outbound_ip"])
        self.assertEqual(payload["expected_outbound_ip"], "203.0.113.8")
        self.assertTrue(payload["validate_account_video"])
        self.assertGreaterEqual(http_client.post.await_args.kwargs["timeout"], 150)

    async def test_forwards_explicit_direct_network_policy(self):
        response = SimpleNamespace(
            status_code=200,
            json=lambda: {"success": True, "data": {"session_id": "creator-test"}},
            text="",
        )
        http_client = SimpleNamespace(post=AsyncMock(return_value=response))
        client = PlaywrightWorkerClient.__new__(PlaywrightWorkerClient)
        client.worker_url = "http://127.0.0.1:7001"
        client.client = http_client

        await client.open_creator_center(
            platform="kuaishou",
            storage_state={"cookies": [{"name": "passToken", "value": "test"}]},
            account_id="account-test",
            url="https://cp.kuaishou.com/statistics/work/photo_123",
            proxy=None,
            disable_proxy=True,
            verify_outbound_ip=False,
            validate_account_video=True,
        )

        payload = http_client.post.await_args.kwargs["json"]
        self.assertIsNone(payload["proxy"])
        self.assertTrue(payload["disable_proxy"])
        self.assertFalse(payload["verify_outbound_ip"])

    async def test_confirms_logged_in_video_pages_for_non_tiktok_platforms(self):
        cases = (
            ("douyin", "https://www.douyin.com/video/123456", "sessionid", ".douyin.com"),
            ("kuaishou", "https://cp.kuaishou.com/statistics/work/photo_123", "passToken", ".kuaishou.com"),
            ("xiaohongshu", "https://www.xiaohongshu.com/explore/note_123", "web_session", ".xiaohongshu.com"),
            ("bilibili", "https://www.bilibili.com/video/BV1TEST123", "SESSDATA", ".bilibili.com"),
        )
        for platform, url, cookie_name, cookie_domain in cases:
            with self.subTest(platform=platform):
                page = SimpleNamespace(
                    url=url,
                    evaluate=AsyncMock(return_value={
                        "login": False,
                        "verification": False,
                        "content": True,
                        "body_length": 100,
                    }),
                )
                context = SimpleNamespace(cookies=AsyncMock(return_value=[{
                    "name": cookie_name,
                    "value": "test",
                    "domain": cookie_domain,
                    "expires": -1,
                }]))

                state, _ = await _classify_account_video_state(platform, page, context, url, 200)

                self.assertEqual(state, "logged_in")

    async def test_confirms_kuaishou_statistics_detail_redirect(self):
        target_url = "https://cp.kuaishou.com/statistics/work/photo_123"
        final_url = "https://cp.kuaishou.com/statistics/article/detail/photo_123"
        page = SimpleNamespace(
            url=final_url,
            evaluate=AsyncMock(return_value={
                "login": False,
                "verification": False,
                "content": True,
                "body_length": 100,
            }),
        )
        context = SimpleNamespace(cookies=AsyncMock(return_value=[{
            "name": "passToken",
            "value": "test",
            "domain": ".kuaishou.com",
            "expires": -1,
        }]))

        state, _ = await _classify_account_video_state(
            "kuaishou",
            page,
            context,
            target_url,
            200,
        )

        self.assertEqual(state, "logged_in")

    async def test_rejects_cross_platform_redirect(self):
        target_url = "https://www.douyin.com/video/123456"
        page = SimpleNamespace(url="https://example.com/video/123456")
        context = SimpleNamespace(cookies=AsyncMock(return_value=[]))

        state, _ = await _classify_account_video_state("douyin", page, context, target_url, 200)

        self.assertEqual(state, "error")

    async def test_worker_rejects_ambiguous_account_video_network_mode(self):
        cases = (
            ({"server": "http://127.0.0.1:18080"}, True),
            (None, False),
        )
        for proxy, disable_proxy in cases:
            with self.subTest(proxy=bool(proxy), disable_proxy=disable_proxy):
                response = await worker_open_creator_center(OpenCreatorCenterRequest(
                    platform="douyin",
                    storage_state={"cookies": []},
                    account_id="account-test",
                    url="https://www.douyin.com/video/123456",
                    proxy=proxy,
                    disable_proxy=disable_proxy,
                    validate_account_video=True,
                ))

                self.assertEqual(response.status_code, 400)
                body = json.loads(response.body)
                self.assertIn("必须且只能选择", body["error"])

    async def test_rejects_worker_cookie_from_lookalike_domain(self):
        page = SimpleNamespace(
            url="https://www.tiktok.com/@creator/video/123456",
            evaluate=AsyncMock(return_value={"profile": True, "login_button": False, "login_form": False}),
        )
        context = SimpleNamespace(cookies=AsyncMock(return_value=[{
            "name": "sessionid",
            "value": "test",
            "domain": "not-tiktok.com",
        }]))

        state, _ = await _classify_tiktok_login_state(page, context, page.url, 200)

        self.assertEqual(state, "session_expired")

    async def test_rejects_tiktok_page_without_positive_login_marker(self):
        page = SimpleNamespace(
            url="https://www.tiktok.com/@creator/video/123456",
            evaluate=AsyncMock(return_value={"profile": False, "login_button": False, "login_form": False}),
        )
        context = SimpleNamespace(cookies=AsyncMock(return_value=[{
            "name": "sessionid",
            "value": "test",
            "domain": ".tiktok.com",
        }]))

        state, _ = await _classify_tiktok_login_state(page, context, page.url, 200)

        self.assertEqual(state, "error")

    async def test_preserves_worker_http_status(self):
        response = SimpleNamespace(
            status_code=401,
            json=lambda: {"success": False, "error": "login expired"},
            text="",
        )
        http_client = SimpleNamespace(post=AsyncMock(return_value=response))
        client = PlaywrightWorkerClient.__new__(PlaywrightWorkerClient)
        client.worker_url = "http://127.0.0.1:7001"
        client.client = http_client

        with self.assertRaises(PlaywrightWorkerResponseError) as raised:
            await client.open_creator_center(
                platform="tiktok",
                storage_state={"cookies": []},
                account_id="account-test",
            )

        self.assertEqual(raised.exception.status_code, 401)

    async def test_does_not_retry_worker_page_validation_failure(self):
        response = SimpleNamespace(
            status_code=502,
            json=lambda: {"success": False, "error": "page validation failed"},
            text="",
        )
        http_client = SimpleNamespace(post=AsyncMock(return_value=response))
        client = PlaywrightWorkerClient.__new__(PlaywrightWorkerClient)
        client.worker_url = "http://127.0.0.1:7001"
        client.client = http_client

        with self.assertRaises(PlaywrightWorkerResponseError) as raised:
            await client.open_creator_center(
                platform="tiktok",
                storage_state={"cookies": []},
                account_id="account-test",
            )

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(http_client.post.await_count, 1)


class AccountVideoRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_account_creator_center_disables_connection_breaking_init_scripts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cookie_path = Path(temp_dir) / "account.json"
            cookie_path.write_text(json.dumps({
                "cookies": [{
                    "name": "sessionid",
                    "value": "test",
                    "domain": ".tiktok.com",
                    "expires": -1,
                }]
            }), encoding="utf-8")
            worker = MagicMock()
            worker.open_creator_center = AsyncMock(return_value={
                "session_id": "creator-test",
                "url": "https://www.tiktok.com/tiktokstudio/content",
            })

            with (
                patch("fastapi_app.api.v1.accounts.router.cookie_manager.get_account_by_id", return_value={
                    "account_id": "account-test",
                    "platform": "tiktok",
                    "cookie_file": str(cookie_path),
                }),
                patch("fastapi_app.api.v1.accounts.router.resolve_cookie_file", return_value=str(cookie_path)),
                patch("playwright_worker.client.get_worker_client", return_value=worker),
            ):
                response = await account_open_creator_center("account-test")

            self.assertTrue(response.success)
            kwargs = worker.open_creator_center.await_args.kwargs
            self.assertFalse(kwargs["enable_fingerprint_init_script"])
            self.assertFalse(kwargs["enable_stealth_init_script"])

    async def test_forwards_every_platform_through_bound_proxy_worker(self):
        cases = (
            ("douyin", "sessionid", ".douyin.com", "123456", "https://www.douyin.com/video/123456"),
            ("kuaishou", "passToken", ".kuaishou.com", "photo_123", "https://cp.kuaishou.com/statistics/work/photo_123"),
            ("xiaohongshu", "web_session", ".xiaohongshu.com", "note_123", "https://www.xiaohongshu.com/explore/note_123"),
            ("bilibili", "SESSDATA", ".bilibili.com", "BV1TEST123", "https://www.bilibili.com/video/BV1TEST123"),
            ("channels", "sessionid", "channels.weixin.qq.com", "channels_123", ""),
            ("tiktok", "sessionid", ".tiktok.com", "123456", ""),
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            cookie_path = Path(temp_dir) / "account.json"
            for platform, cookie_name, cookie_domain, video_id, video_url in cases:
                with self.subTest(platform=platform):
                    cookie_entry = {
                            "name": cookie_name,
                            "value": "test",
                            "domain": cookie_domain,
                            "expires": -1,
                    }
                    cookie_state = (
                        {"cookie_info": {"cookies": [cookie_entry]}}
                        if platform == "bilibili"
                        else {"cookies": [cookie_entry]}
                    )
                    cookie_path.write_text(json.dumps(cookie_state), encoding="utf-8")
                    account = {
                        "account_id": "account-test",
                        "platform": platform,
                        "cookie_file": str(cookie_path),
                        "user_id": "creator" if platform == "tiktok" else "",
                    }
                    worker = MagicMock()
                    worker.open_creator_center = AsyncMock(return_value={
                        "session_id": "creator-test",
                        "url": video_url or "https://example.invalid/rebuilt",
                    })
                    ip_service = MagicMock()
                    ip_service.get_ip_for_account.return_value = SimpleNamespace(
                        protocol="http",
                        status="available",
                    )
                    ip_service.get_playwright_proxy_config.return_value = {
                        "server": "http://127.0.0.1:18080"
                    }

                    with (
                        patch("fastapi_app.api.v1.accounts.router.cookie_manager.get_account_by_id", return_value=account),
                        patch("fastapi_app.api.v1.accounts.router.resolve_cookie_file", return_value=str(cookie_path)),
                        patch("fastapi_app.services.ip_pool_service.get_ip_pool_service", return_value=ip_service),
                        patch("playwright_worker.client.get_worker_client", return_value=worker),
                    ):
                        response = await open_account_video(
                            "account-test",
                            OpenAccountVideoRequest(
                                platform=platform,
                                video_id=video_id,
                                video_url=video_url,
                            ),
                        )

                    self.assertTrue(response.success)
                    self.assertEqual(response.data["network_mode"], "bound_proxy")
                    kwargs = worker.open_creator_center.await_args.kwargs
                    self.assertEqual(kwargs["platform"], platform)
                    self.assertTrue(kwargs["validate_account_video"])
                    self.assertTrue(kwargs["verify_outbound_ip"])
                    self.assertFalse(kwargs["disable_proxy"])
                    self.assertEqual(kwargs["proxy"]["server"], "http://127.0.0.1:18080")

    async def test_unbound_accounts_use_explicit_local_network_for_every_platform(self):
        cases = (
            ("douyin", "sessionid", ".douyin.com", "123456", "https://www.douyin.com/video/123456"),
            ("kuaishou", "passToken", ".kuaishou.com", "photo_123", "https://cp.kuaishou.com/statistics/work/photo_123"),
            ("xiaohongshu", "web_session", ".xiaohongshu.com", "note_123", "https://www.xiaohongshu.com/explore/note_123"),
            ("bilibili", "SESSDATA", ".bilibili.com", "BV1TEST123", "https://www.bilibili.com/video/BV1TEST123"),
            ("channels", "sessionid", "channels.weixin.qq.com", "channels_123", ""),
            ("tiktok", "sessionid", ".tiktok.com", "123456", ""),
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            cookie_path = Path(temp_dir) / "account.json"
            for platform, cookie_name, cookie_domain, video_id, video_url in cases:
                with self.subTest(platform=platform):
                    cookie_entry = {
                        "name": cookie_name,
                        "value": "test",
                        "domain": cookie_domain,
                        "expires": -1,
                    }
                    cookie_state = (
                        {"cookie_info": {"cookies": [cookie_entry]}}
                        if platform == "bilibili"
                        else {"cookies": [cookie_entry]}
                    )
                    cookie_path.write_text(json.dumps(cookie_state), encoding="utf-8")
                    account = {
                        "account_id": "account-test",
                        "platform": platform,
                        "cookie_file": str(cookie_path),
                        "user_id": "creator" if platform == "tiktok" else "",
                    }
                    worker = MagicMock()
                    worker.open_creator_center = AsyncMock(return_value={
                        "session_id": "creator-test",
                        "url": video_url or "https://example.invalid/rebuilt",
                    })
                    ip_service = MagicMock()
                    ip_service.get_ip_for_account.return_value = None

                    with (
                        patch("fastapi_app.api.v1.accounts.router.cookie_manager.get_account_by_id", return_value=account),
                        patch("fastapi_app.api.v1.accounts.router.resolve_cookie_file", return_value=str(cookie_path)),
                        patch("fastapi_app.services.ip_pool_service.get_ip_pool_service", return_value=ip_service),
                        patch("playwright_worker.client.get_worker_client", return_value=worker),
                    ):
                        response = await open_account_video(
                            "account-test",
                            OpenAccountVideoRequest(
                                platform=platform,
                                video_id=video_id,
                                video_url=video_url,
                            ),
                        )

                    self.assertTrue(response.success)
                    self.assertEqual(response.data["network_mode"], "unbound_direct")
                    kwargs = worker.open_creator_center.await_args.kwargs
                    self.assertIsNone(kwargs["proxy"])
                    self.assertTrue(kwargs["disable_proxy"])
                    self.assertFalse(kwargs["verify_outbound_ip"])
                    ip_service.get_playwright_proxy_config.assert_not_called()

    async def test_explicit_direct_binding_uses_local_network(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cookie_path = Path(temp_dir) / "account.json"
            cookie_path.write_text(json.dumps({
                "cookies": [{
                    "name": "sessionid",
                    "value": "test",
                    "domain": ".douyin.com",
                    "expires": -1,
                }]
            }), encoding="utf-8")
            account = {
                "account_id": "account-test",
                "platform": "douyin",
                "cookie_file": str(cookie_path),
            }
            worker = MagicMock()
            worker.open_creator_center = AsyncMock(return_value={"session_id": "creator-test"})
            ip_service = MagicMock()
            ip_service.get_ip_for_account.return_value = SimpleNamespace(
                protocol="direct",
                status="failed",
            )

            with (
                patch("fastapi_app.api.v1.accounts.router.cookie_manager.get_account_by_id", return_value=account),
                patch("fastapi_app.api.v1.accounts.router.resolve_cookie_file", return_value=str(cookie_path)),
                patch("fastapi_app.services.ip_pool_service.get_ip_pool_service", return_value=ip_service),
                patch("playwright_worker.client.get_worker_client", return_value=worker),
            ):
                response = await open_account_video(
                    "account-test",
                    OpenAccountVideoRequest(platform="douyin", video_id="123456"),
                )

            self.assertEqual(response.data["network_mode"], "bound_direct")
            kwargs = worker.open_creator_center.await_args.kwargs
            self.assertIsNone(kwargs["proxy"])
            self.assertTrue(kwargs["disable_proxy"])
            self.assertFalse(kwargs["verify_outbound_ip"])
            ip_service.get_playwright_proxy_config.assert_not_called()

    async def test_unhealthy_bound_proxy_is_blocked_without_direct_retry(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cookie_path = Path(temp_dir) / "account.json"
            cookie_path.write_text(json.dumps({
                "cookies": [{
                    "name": "passToken",
                    "value": "test",
                    "domain": ".kuaishou.com",
                    "expires": -1,
                }]
            }), encoding="utf-8")
            account = {
                "account_id": "account-test",
                "platform": "kuaishou",
                "cookie_file": str(cookie_path),
            }
            worker = MagicMock()
            worker.open_creator_center = AsyncMock()
            ip_service = MagicMock()
            ip_service.get_ip_for_account.return_value = SimpleNamespace(
                protocol="http",
                status="failed",
            )

            with (
                patch("fastapi_app.api.v1.accounts.router.cookie_manager.get_account_by_id", return_value=account),
                patch("fastapi_app.api.v1.accounts.router.resolve_cookie_file", return_value=str(cookie_path)),
                patch("fastapi_app.services.ip_pool_service.get_ip_pool_service", return_value=ip_service),
                patch("playwright_worker.client.get_worker_client", return_value=worker),
            ):
                with self.assertRaisesRegex(HTTPException, "绑定的代理状态"):
                    await open_account_video(
                        "account-test",
                        OpenAccountVideoRequest(platform="kuaishou", video_id="photo_123"),
                    )

            worker.open_creator_center.assert_not_awaited()
            ip_service.get_playwright_proxy_config.assert_not_called()

    async def test_incomplete_bound_proxy_is_blocked_without_direct_retry(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cookie_path = Path(temp_dir) / "account.json"
            cookie_path.write_text(json.dumps({
                "cookies": [{
                    "name": "web_session",
                    "value": "test",
                    "domain": ".xiaohongshu.com",
                    "expires": -1,
                }]
            }), encoding="utf-8")
            account = {
                "account_id": "account-test",
                "platform": "xiaohongshu",
                "cookie_file": str(cookie_path),
            }
            worker = MagicMock()
            worker.open_creator_center = AsyncMock()
            ip_service = MagicMock()
            ip_service.get_ip_for_account.return_value = SimpleNamespace(
                protocol="http",
                status="available",
            )
            ip_service.get_playwright_proxy_config.return_value = None

            with (
                patch("fastapi_app.api.v1.accounts.router.cookie_manager.get_account_by_id", return_value=account),
                patch("fastapi_app.api.v1.accounts.router.resolve_cookie_file", return_value=str(cookie_path)),
                patch("fastapi_app.services.ip_pool_service.get_ip_pool_service", return_value=ip_service),
                patch("playwright_worker.client.get_worker_client", return_value=worker),
            ):
                with self.assertRaisesRegex(HTTPException, "代理配置不完整"):
                    await open_account_video(
                        "account-test",
                        OpenAccountVideoRequest(platform="xiaohongshu", video_id="note_123"),
                    )

            worker.open_creator_center.assert_not_awaited()

    async def test_bound_proxy_worker_failure_never_retries_with_local_network(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cookie_path = Path(temp_dir) / "account.json"
            cookie_path.write_text(json.dumps({
                "cookies": [{
                    "name": "sessionid",
                    "value": "test",
                    "domain": ".tiktok.com",
                    "expires": -1,
                }]
            }), encoding="utf-8")
            account = {
                "account_id": "account-test",
                "platform": "tiktok",
                "cookie_file": str(cookie_path),
                "user_id": "creator",
            }
            worker = MagicMock()
            worker.open_creator_center = AsyncMock(side_effect=PlaywrightWorkerResponseError(
                502,
                "bound proxy outbound validation failed",
            ))
            ip_service = MagicMock()
            ip_service.get_ip_for_account.return_value = SimpleNamespace(
                protocol="http",
                status="available",
            )
            ip_service.get_playwright_proxy_config.return_value = {
                "server": "http://127.0.0.1:18080"
            }

            with (
                patch("fastapi_app.api.v1.accounts.router.cookie_manager.get_account_by_id", return_value=account),
                patch("fastapi_app.api.v1.accounts.router.resolve_cookie_file", return_value=str(cookie_path)),
                patch("fastapi_app.services.ip_pool_service.get_ip_pool_service", return_value=ip_service),
                patch("playwright_worker.client.get_worker_client", return_value=worker),
            ):
                with self.assertRaises(HTTPException) as raised:
                    await open_account_video(
                        "account-test",
                        OpenAccountVideoRequest(platform="tiktok", video_id="123456"),
                    )

            self.assertEqual(raised.exception.status_code, 502)
            self.assertEqual(worker.open_creator_center.await_count, 1)
            kwargs = worker.open_creator_center.await_args.kwargs
            self.assertEqual(kwargs["proxy"]["server"], "http://127.0.0.1:18080")
            self.assertFalse(kwargs["disable_proxy"])


if __name__ == "__main__":
    unittest.main()
