import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

from fastapi_app.api.v1.douyin_outbound_comments import router as outbound_router


class DouyinOutboundCommentApiTests(unittest.IsolatedAsyncioTestCase):
    def test_cookie_identity_mismatch_blocks_delete(self):
        record = {
            "account_uid": "5815528166",
            "account_sec_uid": "MS4wLjAB-expected",
            "account_unique_id": "yzr01",
        }
        storage_state = {
            "origins": [
                {
                    "origin": "https://www.douyin.com",
                    "localStorage": [
                        {
                            "name": "user_info",
                            "value": {
                                "uid": "999",
                                "sec_uid": "MS4wLjAB-other",
                                "unique_id": "other",
                            },
                        }
                    ],
                }
            ]
        }

        with self.assertRaisesRegex(ValueError, "UID 不一致"):
            outbound_router._validate_delete_identity(record, storage_state)

    def test_cookie_identity_match_allows_delete(self):
        record = {
            "account_uid": "5815528166",
            "account_sec_uid": "MS4wLjAB-expected",
            "account_unique_id": "yzr01",
        }
        storage_state = {
            "user_info": {
                "uid": "5815528166",
                "sec_uid": "MS4wLjAB-expected",
                "unique_id": "yzr01",
            }
        }

        outbound_router._validate_delete_identity(record, storage_state)

    async def test_delete_requires_explicit_confirmation(self):
        with self.assertRaisesRegex(HTTPException, "必须明确确认"):
            await outbound_router.delete_outbound_comment(
                1,
                outbound_router.DeleteOutboundCommentRequest(confirm=False),
            )

    async def test_already_deleted_record_is_idempotent(self):
        record = {"id": 1, "status": "deleted", "account_id": "account-1"}
        with patch.object(
            outbound_router.douyin_comment_lifecycle_service,
            "get_comment_by_id",
            return_value=record,
        ):
            result = await outbound_router.delete_outbound_comment(
                1,
                outbound_router.DeleteOutboundCommentRequest(confirm=True),
            )

        self.assertTrue(result.success)
        self.assertEqual(result.data["status"], "deleted")

    async def test_bound_proxy_and_stable_fingerprint_are_used_for_delete(self):
        record = {
            "id": 1,
            "status": "active",
            "account_id": "loch",
            "account_unique_id": "yzr01",
            "cid": "7674841627068449562",
            "video_url": "https://www.douyin.com/video/7674583351902301641",
        }
        deleting = {**record, "status": "deleting"}
        deleted = {**record, "status": "deleted"}
        account = {
            "account_id": "account-1",
            "platform": "douyin",
            "user_id": "yzr01",
            "cookie_file": "douyin_yzr01.json",
        }
        bound_ip = SimpleNamespace(
            protocol="socks5",
            status="available",
            ip="127.0.0.1",
            port=1080,
        )
        ip_service = MagicMock()
        ip_service.get_ip_for_account.return_value = bound_ip
        ip_service.get_playwright_proxy_config.return_value = {
            "server": "socks5://127.0.0.1:1080"
        }
        page = object()
        context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
        browser = SimpleNamespace(close=AsyncMock())
        playwright = SimpleNamespace(stop=AsyncMock())
        playwright_manager = SimpleNamespace(start=AsyncMock(return_value=playwright))
        context_factory = AsyncMock(return_value=(browser, context, {"device_id": "fp-1"}, {}))

        with tempfile.TemporaryDirectory() as temp_dir:
            cookie_path = Path(temp_dir) / "douyin_yzr01.json"
            cookie_path.write_text(json.dumps({"cookies": [{"name": "sessionid", "value": "x"}]}))
            with (
                patch.object(
                    outbound_router.douyin_comment_lifecycle_service,
                    "get_comment_by_id",
                    return_value=record,
                ),
                patch.object(
                    outbound_router.douyin_comment_lifecycle_service,
                    "mark_deleting",
                    return_value=deleting,
                ),
                patch.object(
                    outbound_router.douyin_comment_lifecycle_service,
                    "mark_deleted",
                    return_value=deleted,
                ),
                patch.object(outbound_router.cookie_manager, "get_account_by_id", return_value=None),
                patch.object(
                    outbound_router.cookie_manager,
                    "get_account_by_user_id",
                    return_value=account,
                ),
                patch.object(outbound_router, "resolve_cookie_file", return_value=str(cookie_path)),
                patch.object(outbound_router, "get_ip_pool_service", return_value=ip_service),
                patch.object(outbound_router, "_build_warmup_launch_kwargs", return_value={}),
                patch.object(outbound_router, "async_playwright", return_value=playwright_manager),
                patch.object(outbound_router, "create_context_with_policy", new=context_factory),
                patch.object(
                    outbound_router,
                    "delete_douyin_comment_from_page",
                    new=AsyncMock(return_value={"status": "deleted", "status_code": 0}),
                ),
            ):
                result = await outbound_router.delete_outbound_comment(
                    1,
                    outbound_router.DeleteOutboundCommentRequest(confirm=True),
                )

        self.assertTrue(result.success)
        call = context_factory.await_args.kwargs
        self.assertEqual(call["account_id"], "account-1")
        self.assertEqual(call["launch_kwargs"]["proxy"]["server"], "socks5://127.0.0.1:1080")
        self.assertFalse(call["disable_proxy"])
        self.assertTrue(call["ignore_policy_proxy"])
        self.assertFalse(call["enable_fingerprint_init_script"])
        self.assertFalse(call["enable_stealth_init_script"])
        self.assertTrue(call["require_fingerprint"])

    async def test_delete_rejects_account_identity_mismatch(self):
        record = {
            "id": 1,
            "status": "active",
            "account_id": "account-1",
            "account_unique_id": "yzr01",
            "cid": "7674841627068449562",
            "video_url": "https://www.douyin.com/video/7674583351902301641",
        }
        account = {
            "account_id": "account-1",
            "platform": "douyin",
            "user_id": "loch",
            "cookie_file": "douyin_uid-account-2.json",
        }
        with (
            patch.object(
                outbound_router.douyin_comment_lifecycle_service,
                "get_comment_by_id",
                return_value=record,
            ),
            patch.object(
                outbound_router.douyin_comment_lifecycle_service,
                "mark_delete_failed",
            ) as mark_failed,
            patch.object(outbound_router.cookie_manager, "get_account_by_id", return_value=account),
        ):
            with self.assertRaisesRegex(HTTPException, "身份不一致"):
                await outbound_router.delete_outbound_comment(
                    1,
                    outbound_router.DeleteOutboundCommentRequest(confirm=True),
                )

        mark_failed.assert_called_once_with(1, "评论记录与当前账号身份不一致，已停止删除")

    async def test_delete_resolves_account_by_unique_id_when_record_account_id_is_stale(self):
        record = {
            "id": 1,
            "status": "active",
            "account_id": "loch",
            "account_unique_id": "yzr01",
            "cid": "7674841627068449562",
            "video_url": "https://www.douyin.com/video/7674583351902301641",
        }
        account = {
            "account_id": "account-1",
            "platform": "douyin",
            "user_id": "yzr01",
            "cookie_file": "douyin_yzr01.json",
        }
        deleting = {**record, "status": "deleting"}
        deleted = {**record, "status": "deleted"}
        ip_service = MagicMock()
        ip_service.get_ip_for_account.return_value = None
        page = object()
        context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
        browser = SimpleNamespace(close=AsyncMock())
        playwright = SimpleNamespace(stop=AsyncMock())
        playwright_manager = SimpleNamespace(start=AsyncMock(return_value=playwright))
        context_factory = AsyncMock(return_value=(browser, context, {"device_id": "fp-1"}, {}))

        with tempfile.TemporaryDirectory() as temp_dir:
            cookie_path = Path(temp_dir) / "douyin_yzr01.json"
            cookie_path.write_text(json.dumps({"cookies": [{"name": "sessionid", "value": "x"}]}))
            with (
                patch.object(
                    outbound_router.douyin_comment_lifecycle_service,
                    "get_comment_by_id",
                    return_value=record,
                ),
                patch.object(
                    outbound_router.douyin_comment_lifecycle_service,
                    "mark_deleting",
                    return_value=deleting,
                ),
                patch.object(
                    outbound_router.douyin_comment_lifecycle_service,
                    "mark_deleted",
                    return_value=deleted,
                ),
                patch.object(outbound_router.cookie_manager, "get_account_by_id", return_value=None),
                patch.object(
                    outbound_router.cookie_manager,
                    "get_account_by_user_id",
                    return_value=account,
                ),
                patch.object(outbound_router, "resolve_cookie_file", return_value=str(cookie_path)),
                patch.object(outbound_router, "get_ip_pool_service", return_value=ip_service),
                patch.object(outbound_router, "_build_warmup_launch_kwargs", return_value={}),
                patch.object(outbound_router, "async_playwright", return_value=playwright_manager),
                patch.object(outbound_router, "create_context_with_policy", new=context_factory),
                patch.object(
                    outbound_router,
                    "delete_douyin_comment_from_page",
                    new=AsyncMock(return_value={"status": "deleted", "status_code": 0}),
                ),
            ):
                result = await outbound_router.delete_outbound_comment(
                    1,
                    outbound_router.DeleteOutboundCommentRequest(confirm=True),
                )

        self.assertTrue(result.success)
        call = context_factory.await_args.kwargs
        self.assertEqual(call["account_id"], "account-1")


if __name__ == "__main__":
    unittest.main()
