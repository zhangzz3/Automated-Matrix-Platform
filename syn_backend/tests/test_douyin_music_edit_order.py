"""Cover/caption/music ordering through the real upload coordinator, without I/O."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from platforms.douyin import music as music_module
from platforms.douyin import upload as upload_module


def run_edit(monkeypatch, tmp_path, *, content_type="image", with_music=True, invalid_music=False):
    events = []
    state = {}
    media = tmp_path / ("image.jpg" if content_type == "image" else "video.mp4")
    media.write_bytes(b"test-media")
    cookie = tmp_path / "test-cookie.json"
    cookie.write_text("{}", encoding="utf-8")

    class Locator:
        @property
        def first(self):
            return self

        async def set_input_files(self, *_args, **_kwargs):
            events.append("upload_files")

    class Page:
        def on(self, *_args):
            pass

        def locator(self, *_args):
            return Locator()

    class Context:
        async def new_page(self):
            return Page()

        async def storage_state(self, **_kwargs):
            events.append("save_cookie")

    class Browser:
        async def new_context(self, **_kwargs):
            return Context()

        async def close(self):
            events.append("close")

    class Playwright:
        async def __aenter__(self):
            async def launch(**_kwargs):
                return Browser()
            return SimpleNamespace(chromium=SimpleNamespace(launch=launch))

        async def __aexit__(self, *_args):
            pass

    monkeypatch.setattr(upload_module, "async_playwright", Playwright)
    monkeypatch.setattr(upload_module, "build_browser_args", lambda: {})
    monkeypatch.setattr(upload_module, "build_context_options", lambda **kwargs: kwargs)
    monkeypatch.setattr(upload_module, "resolve_cookie_file", str)
    monkeypatch.setattr(upload_module, "resolve_video_file", str)
    monkeypatch.setattr(upload_module, "probe_video_metadata", lambda _: {"cover_aspect_ratio": "9:16"})

    async def dismiss(*_args, **_kwargs):
        pass
    monkeypatch.setattr(upload_module, "dismiss_douyin_tour", dismiss)

    uploader = upload_module.DouyinUpload()

    def stage(name):
        async def method(*_args, **_kwargs):
            events.append(name)
            return True
        return method

    for method, name in {
        "_goto_upload_page": "navigate", "_check_and_handle_verification": "login_check",
        "_click_image_tab": "image_tab", "_wait_for_upload_page": "upload_page",
        "_wait_for_video_upload": "media_ready", "_wait_cover_modal_closed": "cover_closed",
        "_set_location": "location", "_set_product_link": "product", "_set_schedule_time": "schedule",
        "_debug_dump": "debug",
    }.items():
        monkeypatch.setattr(uploader, method, stage(name))

    async def cover(*_args, **_kwargs):
        events.append("cover")
        if content_type == "image":
            state["duration"] = 0  # Real image cover operation reproduced this reset.

    async def caption(*_args, **_kwargs):
        events.append("caption")
        state["caption"] = "test-title"

    async def select_music(_page, selected):
        events.append("music")
        state["music_id"] = selected["music_id"]
        state["duration"] = 0 if invalid_music else selected["duration"]
        return {**selected, "verified": True}

    async def verify(*_args, **_kwargs):
        events.append("verify")
        if state.get("duration") != 22:
            raise RuntimeError("Music duration reset; publishing must stop")

    async def publish(*_args, **_kwargs):
        events.append("publish")
        assert state["caption"] == "test-title"
        return {"url": "test://not-a-platform"}

    monkeypatch.setattr(uploader, "_set_thumbnail_best_effort", cover)
    monkeypatch.setattr(uploader, "_fill_title_and_tags", caption)
    monkeypatch.setattr(uploader, "_set_music", select_music)
    monkeypatch.setattr(uploader, "_publish_video", publish)
    monkeypatch.setattr(music_module, "verify_music_on_form", verify)
    music = {"music_id": "test-music", "music_name": "test-song", "music_author": "test-author",
             "source": "recommend", "category_id": "1", "duration": 22}
    result = asyncio.run(uploader.upload(
        account_file=str(cookie), title="test-title", file_path=str(media), tags=[],
        content_type=content_type, image_paths=[str(media)] if content_type == "image" else [],
        music=music if with_music else None, publish_date=datetime.now() + timedelta(hours=3),
        location="test-location", product_link="https://example.invalid/test", product_title="test-product",
    ))
    return result, events, state


def test_image_music_is_selected_after_all_form_edits(monkeypatch, tmp_path):
    result, events, state = run_edit(monkeypatch, tmp_path)
    assert result["success"] is True
    assert events.index("cover") < events.index("caption") < events.index("music")
    assert all(events.index(name) < events.index("music") for name in ("location", "product", "schedule"))
    assert events.index("music") < events.index("verify") < events.index("publish")
    assert events[events.index("music") + 1:events.index("publish")] == ["verify"]
    assert state["duration"] == 22
    assert state["music_id"] == "test-music"


def test_image_without_music_preserves_existing_workflow(monkeypatch, tmp_path):
    result, events, _ = run_edit(monkeypatch, tmp_path, with_music=False)
    assert result["success"] is True
    assert "music" not in events and "verify" not in events
    assert events.index("cover") < events.index("caption") < events.index("publish")


def test_video_music_keeps_existing_order(monkeypatch, tmp_path):
    result, events, _ = run_edit(monkeypatch, tmp_path, content_type="video")
    assert result["success"] is True
    assert events.index("caption") < events.index("music") < events.index("cover")
    assert events.index("verify") < events.index("publish")


def test_video_without_music_still_waits_for_upload_before_cover(monkeypatch, tmp_path):
    result, events, _ = run_edit(monkeypatch, tmp_path, content_type="video", with_music=False)
    assert result["success"] is True
    assert "music" not in events and "verify" not in events
    assert events.index("caption") < events.index("media_ready") < events.index("cover")
    assert events.index("cover") < events.index("publish")


def test_invalid_music_still_blocks_publish_and_cookie_save(monkeypatch, tmp_path):
    result, events, _ = run_edit(monkeypatch, tmp_path, invalid_music=True)
    assert result["success"] is False
    assert "Music duration reset" in result["message"]
    assert "publish" not in events and "save_cookie" not in events
