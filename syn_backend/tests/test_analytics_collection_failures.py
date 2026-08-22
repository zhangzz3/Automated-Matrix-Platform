import unittest
from unittest.mock import patch

from fastapi_app.api.v1.analytics.router import (
    _collection_failed_accounts,
    _collection_response,
)


class AnalyticsCollectionFailureTests(unittest.TestCase):
    def setUp(self):
        self.accounts = [
            {
                "account_id": "account-a",
                "platform": "tiktok",
                "status": "valid",
                "name": "内部名称",
                "original_name": "TikTok主账号",
                "user_id": "@main",
            },
            {
                "account_id": "account-b",
                "platform": "tiktok",
                "status": "valid",
                "name": "TikTok备用账号",
                "original_name": "",
                "user_id": "@backup",
            },
        ]

    def test_account_failure_contains_display_name_platform_and_reason(self):
        result = {
            "total": 2,
            "success": 1,
            "failed": 1,
            "details": [
                {
                    "account_id": "account-a",
                    "platform": "tiktok",
                    "success": False,
                    "error": "Cookie 已失效",
                }
            ],
        }

        with patch(
            "fastapi_app.api.v1.analytics.router.cookie_manager.list_flat_accounts",
            return_value=self.accounts,
        ):
            failures = _collection_failed_accounts("tiktok", result)

        self.assertEqual(
            failures,
            [
                {
                    "platform": "tiktok",
                    "platform_label": "TikTok",
                    "account_id": "account-a",
                    "account_name": "TikTok主账号",
                    "reason": "Cookie 已失效",
                }
            ],
        )

    def test_platform_error_expands_to_each_selected_account(self):
        result = {
            "total": 2,
            "success": 0,
            "failed": 2,
            "error": "TikTok采集超时",
        }

        with patch(
            "fastapi_app.api.v1.analytics.router.cookie_manager.list_flat_accounts",
            return_value=self.accounts,
        ):
            failures = _collection_failed_accounts(
                "tiktok",
                result,
                account_ids=["account-a", "account-b"],
            )

        self.assertEqual([item["account_name"] for item in failures], ["TikTok主账号", "TikTok备用账号"])
        self.assertTrue(all(item["reason"] == "TikTok采集超时" for item in failures))

    def test_combined_response_flattens_nested_platform_failures(self):
        result = {
            "total": 2,
            "success": 1,
            "failed": 1,
            "details": [
                {
                    "platform": "tiktok",
                    "total": 2,
                    "success": 1,
                    "failed": 1,
                    "details": [
                        {
                            "account": "TikTok备用账号",
                            "account_id": "account-b",
                            "platform": "tiktok",
                            "success": False,
                            "error": "代理连接失败",
                        }
                    ],
                }
            ],
        }

        with patch(
            "fastapi_app.api.v1.analytics.router.cookie_manager.list_flat_accounts",
            return_value=self.accounts,
        ):
            response = _collection_response("all", result)

        self.assertTrue(response["success"])
        self.assertEqual(response["data"]["failed_accounts"][0]["account_id"], "account-b")
        self.assertEqual(response["data"]["failed_accounts"][0]["reason"], "代理连接失败")

    def test_same_account_multiple_errors_are_merged(self):
        result = {
            "total": 1,
            "success": 0,
            "failed": 1,
            "errors": [
                {"account_id": "account-a", "error": "Cookie 已失效"},
                {"account_id": "account-a", "error": "重新登录后再试"},
            ],
        }

        with patch(
            "fastapi_app.api.v1.analytics.router.cookie_manager.list_flat_accounts",
            return_value=self.accounts,
        ):
            failures = _collection_failed_accounts("tiktok", result)

        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["account_name"], "TikTok主账号")
        self.assertEqual(failures[0]["reason"], "Cookie 已失效；重新登录后再试")

    def test_accounts_with_same_error_are_not_merged_when_ids_are_missing(self):
        result = {
            "total": 2,
            "success": 0,
            "failed": 2,
            "errors": [
                {"account": "TikTok主账号", "error": "代理连接失败"},
                {"account": "TikTok备用账号", "error": "代理连接失败"},
            ],
        }

        with patch(
            "fastapi_app.api.v1.analytics.router.cookie_manager.list_flat_accounts",
            return_value=self.accounts,
        ):
            failures = _collection_failed_accounts("tiktok", result)

        self.assertEqual([item["account_name"] for item in failures], ["TikTok主账号", "TikTok备用账号"])

    def test_selected_accounts_that_never_enter_collector_are_named(self):
        result = {"total": 0, "success": 0, "failed": 0, "details": []}

        with patch(
            "fastapi_app.api.v1.analytics.router.cookie_manager.list_flat_accounts",
            return_value=self.accounts,
        ):
            failures = _collection_failed_accounts(
                "tiktok",
                result,
                account_ids=["account-a"],
            )

        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["account_name"], "TikTok主账号")
        self.assertIn("未进入采集流程", failures[0]["reason"])

        with patch(
            "fastapi_app.api.v1.analytics.router.cookie_manager.list_flat_accounts",
            return_value=self.accounts,
        ):
            response = _collection_response(
                "tiktok",
                {"total": 0, "success": 0, "failed": 0, "details": []},
                account_ids=["account-a"],
            )

        self.assertEqual(response["data"]["failed"], 1)
        self.assertEqual(response["data"]["total"], 1)


if __name__ == "__main__":
    unittest.main()
