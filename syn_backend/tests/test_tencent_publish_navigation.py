import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from uploader.tencent_uploader.main import (
    _channels_publish_success_visible,
    format_str_for_short_title,
)


def test_channels_short_title_uses_visible_characters_for_minimum_length():
    value = format_str_for_short_title("qq")

    assert value == "qq视频分享"
    assert len(value) == 6
    assert value.strip() == value


def test_channels_short_title_is_capped_at_sixteen_characters():
    value = format_str_for_short_title("这是一个超过十六个字的视频号短标题测试")

    assert len(value) == 16


def test_channels_publish_success_detects_published_toast():
    page = SimpleNamespace(evaluate=AsyncMock(return_value=True))

    assert asyncio.run(_channels_publish_success_visible(page)) is True
