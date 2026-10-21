import asyncio

import pytest

from app_new.platforms.tiktok import TikTokAdapter
from app_new.platforms.base import UserInfo
from fastapi_app.api.v1.account_warmup.router import _account_display_name
from fastapi_app.api.v1.auth.router import _prefer_tiktok_interface_identity


class _FakePage:
    def __init__(self):
        self.response_handler = None

    def on(self, event, handler):
        assert event == "response"
        self.response_handler = handler


class _FakeResponse:
    url = "https://www.tiktok.com/api/post/item_list/?cursor=0"

    async def json(self):
        return {
            "itemList": [
                {
                    "author": {
                        "nickname": "user100000000001",
                        "uniqueId": "user100000000001",
                    }
                }
            ]
        }


@pytest.mark.asyncio
async def test_tiktok_identity_listener_captures_post_list_response():
    adapter = TikTokAdapter()
    page = _FakePage()

    adapter._attach_identity_response_listener(page)
    page.response_handler(_FakeResponse())
    await asyncio.sleep(0.01)

    assert adapter._interface_user_info["nickname"] == "user100000000001"
    assert adapter._interface_user_info["unique_id"] == "user100000000001"


def test_tiktok_post_list_api_prefers_nickname_as_user_id():
    payload = {
        "itemList": [
            {
                "author": {
                    "nickname": "user100000000001",
                    "uniqueId": "user100000000001",
                    "secUid": "sec-user",
                }
            }
        ]
    }

    identity = TikTokAdapter._extract_interface_identity(payload)

    assert identity["nickname"] == "user100000000001"
    assert identity["unique_id"] == "user100000000001"
    assert identity["sec_uid"] == "sec-user"


def test_tiktok_post_list_api_supports_snake_case_and_nested_data():
    payload = {
        "data": {
            "item_list": [
                {
                    "author": {
                        "unique_id": "creator_handle",
                        "sec_uid": "sec-user",
                    }
                }
            ]
        }
    }

    identity = TikTokAdapter._extract_interface_identity(payload)

    assert identity == {
        "nickname": "",
        "unique_id": "creator_handle",
        "sec_uid": "sec-user",
    }


def test_tiktok_post_list_api_does_not_treat_cookie_like_values_as_identity():
    payload = {
        "itemList": [
            {
                "author": {
                    "nickname": "",
                    "uniqueId": "",
                    "secUid": "",
                }
            }
        ]
    }

    assert TikTokAdapter._extract_interface_identity(payload) == {}


def test_tiktok_interface_nickname_overrides_numeric_dom_name():
    adapter = TikTokAdapter()
    adapter._interface_user_info = {
        "nickname": "user100000000001",
        "unique_id": "user100000000001",
        "sec_uid": "sec-user",
    }
    user_info = UserInfo(user_id="123456789", name="123456789")

    adapter._apply_interface_identity(user_info)

    assert user_info.user_id == "user100000000001"
    assert user_info.name == "user100000000001"
    assert user_info.username == "user100000000001"
    assert user_info.extra["identity_source"] == "tiktok_post_item_list_api"


def test_tiktok_warmup_display_prefers_interface_username_over_legacy_numeric_name():
    account = {
        "platform": "tiktok",
        "account_id": "account_legacy",
        "name": "123456789",
        "original_name": "123456789",
        "user_id": "user100000000001",
    }

    assert _account_display_name(account) == "user100000000001"
    assert account["account_id"] == "account_legacy"


def test_tiktok_save_promotes_interface_nickname_before_persistence():
    user_info = {
        "user_id": "123456789",
        "name": "123456789",
        "extra": {
            "identity_source": "tiktok_post_item_list_api",
            "nickname": "user100000000001",
            "unique_id": "user100000000001",
        },
    }

    result = _prefer_tiktok_interface_identity(user_info)

    assert result["user_id"] == "user100000000001"
    assert result["name"] == "user100000000001"
