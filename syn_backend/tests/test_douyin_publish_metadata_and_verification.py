import asyncio

import pytest

from platforms.douyin.upload import DouyinUpload
from platforms.verification import VerificationManager
from fastapi_app.api.v1.publish.services import PublishService


class _FakeLocator:
    def __init__(self, visible: bool):
        self._visible = visible
        self.first = self

    async def count(self):
        return 1 if self._visible else 0

    async def is_visible(self, timeout=None):
        return self._visible


class _FakeScope:
    def __init__(self, visible_selectors=None):
        self.visible_selectors = set(visible_selectors or [])

    def locator(self, selector):
        return _FakeLocator(selector in self.visible_selectors)


class _FakePage(_FakeScope):
    def __init__(self, frames=None, visible_selectors=None):
        super().__init__(visible_selectors)
        self.main_frame = object()
        self.frames = [self.main_frame, *(frames or [])]


def test_douyin_video_description_removes_legacy_title_and_tags():
    cleaned = DouyinUpload._clean_video_description(
        "独立标题",
        "独立标题\n这是真正文案 #测试 #旅行",
        ["测试", "旅行"],
    )

    assert cleaned == "这是真正文案"


def test_douyin_finds_current_video_introduction_textarea():
    selector = 'textarea[placeholder*="添加作品简介"]'
    page = _FakePage(visible_selectors={selector})

    editor, matched_selector = asyncio.run(DouyinUpload()._find_video_description_editor(page))

    assert editor is not None
    assert matched_selector == selector


def test_empty_item_description_falls_back_to_stored_material_description():
    assert PublishService._resolve_description("", "", "素材库文案") == "素材库文案"
    assert PublishService._resolve_description("任务文案", "全局文案", "素材库文案") == "任务文案"


def test_douyin_detects_sms_verification_inside_iframe():
    iframe = _FakeScope({"input[placeholder*='验证码']"})
    page = _FakePage(frames=[iframe])

    challenge = asyncio.run(DouyinUpload()._detect_verification_challenge(page))

    assert challenge is not None
    assert challenge["type"] == "sms"
    assert challenge["scope"] is iframe


def test_douyin_detects_interactive_verification_inside_iframe():
    iframe = _FakeScope({"text=请完成验证"})
    page = _FakePage(frames=[iframe])

    challenge = asyncio.run(DouyinUpload()._detect_verification_challenge(page))

    assert challenge is not None
    assert challenge["type"] == "manual"
    assert challenge["scope"] is iframe


def test_verification_event_does_not_silently_fallback_without_redis(monkeypatch):
    manager = VerificationManager()
    monkeypatch.delenv("SYNAPSE_ALLOW_IN_MEMORY_VERIFICATION", raising=False)
    monkeypatch.setattr(manager, "_redis", lambda: None)

    with pytest.raises(RuntimeError, match="VERIFICATION_EVENT_DELIVERY_FAILED"):
        manager.request_verification(
            account_id="account-1",
            platform=3,
            message="请输入验证码",
        )

    assert manager.otp_events == []
