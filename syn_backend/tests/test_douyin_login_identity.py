import pytest

from app_new.platforms.douyin import DouyinAdapter
from fastapi_app.api.v1.auth.services import DouyinLoginService


class _TextNode:
    def __init__(self, text: str):
        self._text = text

    async def inner_text(self) -> str:
        return self._text


class _DouyinIdentityPage:
    async def wait_for_selector(self, selector: str, timeout: int = 0):
        if "unique_id-" in selector:
            return _TextNode("抖音号：yzr01")
        if "name-_lSSDc" in selector:
            return _TextNode("Loch")
        return None

    async def inner_text(self, selector: str) -> str:
        assert selector == "body"
        return "Loch\n抖音号：yzr01"

    async def query_selector(self, selector: str):
        return None

    async def evaluate(self, script: str):
        return None


@pytest.mark.asyncio
async def test_worker_adapter_keeps_douyin_name_and_id_separate(monkeypatch):
    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("app_new.platforms.douyin.asyncio.sleep", no_sleep)

    result = await DouyinAdapter()._extract_user_info(_DouyinIdentityPage(), [])

    assert result.name == "Loch"
    assert result.user_id == "yzr01"


@pytest.mark.asyncio
async def test_legacy_login_service_keeps_douyin_name_and_id_separate(monkeypatch):
    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("fastapi_app.api.v1.auth.services.asyncio.sleep", no_sleep)

    result = await DouyinLoginService.get_user_info_from_page(_DouyinIdentityPage(), [])

    assert result["name"] == "Loch"
    assert result["user_id"] == "yzr01"
