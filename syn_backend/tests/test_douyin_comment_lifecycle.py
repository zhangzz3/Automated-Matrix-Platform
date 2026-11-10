import asyncio
import importlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi_app.services.douyin_comment_lifecycle_service import DouyinCommentLifecycleService
from fastapi_app.services import douyin_comment_lifecycle_browser as lifecycle_browser


warmup = importlib.import_module("fastapi_app.api.v1.account_warmup.router")


def _response(
    *,
    url: str = "https://www.douyin.com/aweme/v1/web/comment/publish/",
    method: str = "POST",
    aweme_id: str = "7674583351902301641",
    text: str = "好看",
):
    request = SimpleNamespace(
        method=method,
        post_data=f"aweme_id={aweme_id}&text={text}&text_extra=%5B%5D",
    )
    return SimpleNamespace(url=url, request=request)


class DouyinCommentPublishMatchingTests(unittest.TestCase):
    def test_publish_request_form_is_parsed_without_losing_large_ids(self):
        request = SimpleNamespace(
            post_data=(
                "aweme_id=7674583351902301641&text=%E5%A5%BD%E7%9C%8B&"
                "reply_id=0&reply_to_reply_id=0"
            )
        )

        result = warmup._parse_douyin_comment_publish_request(request)

        self.assertEqual(result["aweme_id"], "7674583351902301641")
        self.assertEqual(result["text"], "好看")
        self.assertEqual(result["reply_id"], "0")

    def test_response_match_requires_post_exact_endpoint_aweme_and_text(self):
        expected = {
            "expected_aweme_id": "7674583351902301641",
            "expected_text": "好看",
        }

        self.assertTrue(
            warmup._matches_douyin_comment_publish_response(_response(), **expected)
        )
        self.assertFalse(
            warmup._matches_douyin_comment_publish_response(
                _response(method="GET"), **expected
            )
        )
        self.assertFalse(
            warmup._matches_douyin_comment_publish_response(
                _response(url="https://www.douyin.com/other/publish"), **expected
            )
        )
        self.assertFalse(
            warmup._matches_douyin_comment_publish_response(
                _response(aweme_id="999"), **expected
            )
        )
        self.assertFalse(
            warmup._matches_douyin_comment_publish_response(
                _response(text="另一条评论"), **expected
            )
        )
        self.assertFalse(
            warmup._matches_douyin_comment_publish_response(
                _response(aweme_id=""), **expected
            )
        )

    def test_parallel_pages_are_correlated_by_aweme_and_text(self):
        first = _response(aweme_id="111", text="评论A")
        second = _response(aweme_id="222", text="评论B")

        self.assertTrue(
            warmup._matches_douyin_comment_publish_response(
                first, expected_aweme_id="111", expected_text="评论A"
            )
        )
        self.assertFalse(
            warmup._matches_douyin_comment_publish_response(
                second, expected_aweme_id="111", expected_text="评论A"
            )
        )

    def test_aweme_id_is_extracted_from_video_or_modal_url(self):
        self.assertEqual(
            warmup._extract_douyin_aweme_id(
                "https://www.douyin.com/video/7674583351902301641"
            ),
            "7674583351902301641",
        )
        self.assertEqual(
            warmup._extract_douyin_aweme_id(
                "https://www.douyin.com/search/test?modal_id=7674583351902301641"
            ),
            "7674583351902301641",
        )


class _FakeResponse:
    def __init__(self):
        self.url = "https://www.douyin.com/aweme/v1/web/comment/publish/?aid=6383"
        self.request = SimpleNamespace(
            method="POST",
            post_data=(
                "aweme_id=7674583351902301641&text=%E5%A5%BD%E7%9C%8B&"
                "text_extra=%5B%5D"
            ),
        )

    async def json(self):
        return {
            "status_code": 0,
            "comment": {
                "cid": "7674841627068449562",
                "create_time": 1786938670,
                "reply_id": "0",
                "reply_to_reply_id": "0",
                "text": "好看",
                "user": {
                    "uid": "5815528166",
                    "sec_uid": "MS4wLjAB-test",
                    "unique_id": "yzr01",
                },
            },
        }


class _FakeResponseInfo:
    def __init__(self, response):
        self.response = response

    @property
    def value(self):
        async def _value():
            return self.response

        return _value()


class _FakeExpectResponse:
    def __init__(self, response, predicate):
        self.response = response
        self.predicate = predicate
        self.info = _FakeResponseInfo(response)

    async def __aenter__(self):
        return self.info

    async def __aexit__(self, exc_type, exc, traceback):
        if exc_type is None and not self.predicate(self.response):
            raise AssertionError("response predicate did not match the publish response")


class _FakeKeyboard:
    async def type(self, text, delay=None):
        return None

    async def press(self, key):
        return None


class _FakePage:
    def __init__(self):
        self.url = "https://www.douyin.com/video/7674583351902301641"
        self.viewport_size = {"width": 1280, "height": 720}
        self.keyboard = _FakeKeyboard()
        self.mouse = SimpleNamespace(click=AsyncMock())
        self.response = _FakeResponse()
        self._listeners = {}

    async def evaluate(self, script, arg=None):
        return True

    def on(self, event, listener):
        self._listeners.setdefault(event, []).append(listener)

    def remove_listener(self, event, listener):
        listeners = self._listeners.get(event, [])
        if listener in listeners:
            listeners.remove(listener)

    def emit_response(self, response=None):
        response = response or self.response
        for listener in list(self._listeners.get("response", [])):
            listener(response)

    def response_listener_count(self):
        return len(self._listeners.get("response", []))

    def expect_response(self, predicate, timeout):
        self.expect_timeout = timeout
        self.publish_response_predicate = predicate
        return _FakeExpectResponse(self.response, predicate)


def _send_button_for(page):
    return SimpleNamespace(click=AsyncMock(side_effect=page.emit_response))


class DouyinCommentPublishCaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_comment_image_upload_accepts_file_chooser_preview(self):
        image_path = Path(tempfile.gettempdir()) / "douyin-comment-test.png"
        image_path.write_bytes(b"test-image")
        button = SimpleNamespace(first=None, click=AsyncMock())
        button.first = button
        file_chooser = SimpleNamespace(set_files=AsyncMock())

        class FileChooserContext:
            async def __aenter__(self):
                return SimpleNamespace(value=self._value())

            async def __aexit__(self, exc_type, exc, traceback):
                return False

            async def _value(self):
                return file_chooser

        page = SimpleNamespace(
            evaluate=AsyncMock(side_effect=[True, {"attached": True}]),
            locator=MagicMock(return_value=button),
            expect_file_chooser=MagicMock(return_value=FileChooserContext()),
            wait_for_timeout=AsyncMock(),
        )
        editor = SimpleNamespace(bounding_box=AsyncMock(return_value={"x": 900, "y": 600, "width": 200, "height": 40}))

        try:
            with patch.object(warmup, "_log_douyin_comment_stage") as log_stage:
                result = await warmup._upload_douyin_comment_images(
                    page,
                    editor,
                    [image_path],
                    record_id="image-file-chooser",
                )
        finally:
            image_path.unlink(missing_ok=True)

        self.assertTrue(result)
        button.click.assert_awaited_once()
        file_chooser.set_files.assert_awaited_once_with([str(image_path.resolve())])
        self.assertEqual(log_stage.call_args.args[:2], ("image-file-chooser", "comment_images_uploaded"))
        self.assertEqual(log_stage.call_args.kwargs["method"], "file_chooser")

    async def test_send_comment_reports_image_upload_failure_without_clicking_send(self):
        page = _FakePage()
        editor = SimpleNamespace()
        send_button = _send_button_for(page)

        with (
            patch.object(warmup, "_human_delay", new=AsyncMock()),
            patch.object(warmup, "_current_douyin_aweme_id", new=AsyncMock(return_value=page.url.rsplit("/", 1)[-1])),
            patch.object(warmup, "_find_douyin_comment_editor", new=AsyncMock(return_value=editor)),
            patch.object(warmup, "_fill_douyin_comment_editor", new=AsyncMock(return_value=True)),
            patch.object(warmup, "_upload_douyin_comment_images", new=AsyncMock(return_value=False)),
            patch.object(warmup, "_find_douyin_comment_send_button", new=AsyncMock(return_value=send_button)),
        ):
            result = await warmup._send_comment_in_panel(
                page,
                "图文评论",
                record_id="image-upload-failed",
                image_paths=["C:/missing/comment.png"],
            )

        self.assertEqual(
            result,
            {
                "image_upload_failed": True,
                "error": "抖音评论图片上传失败，未点击发送",
            },
        )
        send_button.click.assert_not_awaited()

    async def test_send_comment_captures_cid_and_persists_lifecycle_record(self):
        page = _FakePage()
        editor = SimpleNamespace()
        send_button = _send_button_for(page)
        persisted = {
            "storage": "database",
            "record": {"cid": "7674841627068449562"},
        }

        with (
            patch.object(warmup, "_human_delay", new=AsyncMock()),
            patch.object(
                warmup,
                "_douyin_comment_verification_required",
                new=AsyncMock(return_value=False),
            ),
            patch.object(
                warmup,
                "_find_douyin_comment_editor",
                new=AsyncMock(return_value=editor),
            ),
            patch.object(
                warmup,
                "_fill_douyin_comment_editor",
                new=AsyncMock(return_value=True),
            ),
            patch.object(
                warmup,
                "_find_douyin_comment_send_button",
                new=AsyncMock(return_value=send_button),
            ),
            patch.object(
                warmup.douyin_comment_lifecycle_service,
                "persist_published_comment",
                return_value=persisted,
            ) as persist,
        ):
            result = await warmup._send_comment_in_panel(
                page,
                "好看",
                account_id="account-1",
                record_id="record-1",
            )

        self.assertEqual(result, persisted)
        send_button.click.assert_awaited_once()
        self.assertEqual(page.response_listener_count(), 0)
        lifecycle_record = persist.call_args.args[0]
        self.assertEqual(lifecycle_record["cid"], "7674841627068449562")
        self.assertEqual(lifecycle_record["aweme_id"], "7674583351902301641")
        self.assertEqual(lifecycle_record["account_id"], "account-1")
        self.assertEqual(lifecycle_record["account_uid"], "5815528166")
        self.assertEqual(lifecycle_record["status"], "active")

    async def test_send_comment_waits_for_verification_before_returning(self):
        page = _FakePage()
        editor = SimpleNamespace()
        send_button = _send_button_for(page)
        persisted = {
            "storage": "database",
            "record": {"cid": "7674841627068449562"},
        }
        states = []

        with (
            patch.object(warmup, "_human_delay", new=AsyncMock()),
            patch.object(
                warmup,
                "_douyin_comment_verification_required",
                new=AsyncMock(return_value=True),
            ),
            patch.object(
                warmup,
                "_wait_for_douyin_comment_verification",
                new=AsyncMock(side_effect=lambda *_args, **_kwargs: (page.emit_response(), True)[1]),
            ) as wait_for_verification,
            patch.object(
                warmup,
                "_find_douyin_comment_editor",
                new=AsyncMock(return_value=editor),
            ),
            patch.object(
                warmup,
                "_fill_douyin_comment_editor",
                new=AsyncMock(return_value=True),
            ),
            patch.object(
                warmup,
                "_find_douyin_comment_send_button",
                new=AsyncMock(return_value=send_button),
            ),
            patch.object(
                warmup.douyin_comment_lifecycle_service,
                "persist_published_comment",
                return_value=persisted,
            ),
        ):
            result = await warmup._send_comment_in_panel(
                page,
                "好看",
                account_id="account-1",
                record_id="search_outreach-1",
                wait_for_verification=True,
                verification_state_callback=states.append,
            )

        self.assertEqual(result, persisted)
        wait_for_verification.assert_awaited_once_with(page, timeout_seconds=120)
        self.assertEqual(states, ["waiting_verification", "running"])
        send_button.click.assert_awaited_once()

    async def test_send_comment_ignores_challenge_response_and_uses_post_verification_cid(self):
        class ChallengeResponse(_FakeResponse):
            async def json(self):
                return {"status_code": 8, "message": "需要验证"}

        page = _FakePage()
        challenge_response = ChallengeResponse()
        final_response = _FakeResponse()
        editor = SimpleNamespace()

        async def click():
            page.emit_response(challenge_response)

        async def complete_verification(*_args, **_kwargs):
            page.emit_response(final_response)
            return True

        send_button = SimpleNamespace(click=AsyncMock(side_effect=click))
        persisted = {
            "storage": "database",
            "record": {"cid": "7674841627068449562"},
        }

        with (
            patch.object(warmup, "_human_delay", new=AsyncMock()),
            patch.object(warmup, "_douyin_comment_verification_required", new=AsyncMock(return_value=True)),
            patch.object(
                warmup,
                "_wait_for_douyin_comment_verification",
                new=AsyncMock(side_effect=complete_verification),
            ),
            patch.object(warmup, "_find_douyin_comment_editor", new=AsyncMock(return_value=editor)),
            patch.object(warmup, "_fill_douyin_comment_editor", new=AsyncMock(return_value=True)),
            patch.object(warmup, "_find_douyin_comment_send_button", new=AsyncMock(return_value=send_button)),
            patch.object(
                warmup.douyin_comment_lifecycle_service,
                "persist_published_comment",
                return_value=persisted,
            ),
        ):
            result = await warmup._send_comment_in_panel(
                page,
                "好看",
                account_id="account-1",
                record_id="verification-two-responses",
                wait_for_verification=True,
                expected_aweme_id="7674583351902301641",
            )

        self.assertEqual(result, persisted)
        send_button.click.assert_awaited_once()
        self.assertEqual(page.response_listener_count(), 0)

    async def test_send_comment_reports_verification_timeout_without_retrying(self):
        page = _FakePage()
        editor = SimpleNamespace()
        send_button = _send_button_for(page)
        states = []

        with (
            patch.object(warmup, "_human_delay", new=AsyncMock()),
            patch.object(
                warmup,
                "_douyin_comment_verification_required",
                new=AsyncMock(return_value=True),
            ),
            patch.object(
                warmup,
                "_wait_for_douyin_comment_verification",
                new=AsyncMock(return_value=False),
            ),
            patch.object(
                warmup,
                "_find_douyin_comment_editor",
                new=AsyncMock(return_value=editor),
            ),
            patch.object(
                warmup,
                "_fill_douyin_comment_editor",
                new=AsyncMock(return_value=True),
            ),
            patch.object(
                warmup,
                "_find_douyin_comment_send_button",
                new=AsyncMock(return_value=send_button),
            ),
        ):
            result = await warmup._send_comment_in_panel(
                page,
                "好看",
                record_id="search_outreach-timeout",
                wait_for_verification=True,
                verification_state_callback=states.append,
            )

        self.assertTrue(result["verification_required"])
        self.assertFalse(result["verification_completed"])
        self.assertEqual(states, ["waiting_verification"])
        send_button.click.assert_awaited_once()

    async def test_send_comment_marks_visible_publish_feedback_as_unconfirmed_after_verification(self):
        class UnreadableResponse(_FakeResponse):
            async def json(self):
                raise ValueError("not json")

        page = _FakePage()
        page.response = UnreadableResponse()
        editor = SimpleNamespace()
        send_button = _send_button_for(page)

        with (
            patch.object(warmup, "_human_delay", new=AsyncMock()),
            patch.object(warmup, "_douyin_comment_verification_required", new=AsyncMock(return_value=True)),
            patch.object(
                warmup,
                "_wait_for_douyin_comment_verification",
                new=AsyncMock(side_effect=lambda *_args, **_kwargs: (page.emit_response(), True)[1]),
            ),
            patch.object(warmup, "_douyin_comment_publish_ui_confirmed", new=AsyncMock(return_value=True)),
            patch.object(warmup, "_find_douyin_comment_editor", new=AsyncMock(return_value=editor)),
            patch.object(warmup, "_fill_douyin_comment_editor", new=AsyncMock(return_value=True)),
            patch.object(warmup, "_find_douyin_comment_send_button", new=AsyncMock(return_value=send_button)),
        ):
            result = await warmup._send_comment_in_panel(
                page,
                "好看",
                record_id="verification-unconfirmed",
                wait_for_verification=True,
                expected_aweme_id="7674583351902301641",
            )

        self.assertTrue(result["publish_unconfirmed"])
        self.assertTrue(result["verification_completed"])
        send_button.click.assert_awaited_once()

    async def test_send_comment_stops_immediately_when_editor_is_missing(self):
        page = _FakePage()
        with patch.object(
            warmup,
            "_find_douyin_comment_editor",
            new=AsyncMock(return_value=None),
        ):
            result = await warmup._send_comment_in_panel(page, "好看", record_id="record-1")

        self.assertIsNone(result)
        self.assertFalse(hasattr(page, "expect_timeout"))

    async def test_send_comment_stops_immediately_when_send_button_is_missing(self):
        page = _FakePage()
        editor = SimpleNamespace()
        with (
            patch.object(
                warmup,
                "_find_douyin_comment_editor",
                new=AsyncMock(return_value=editor),
            ),
            patch.object(
                warmup,
                "_fill_douyin_comment_editor",
                new=AsyncMock(return_value=True),
            ),
            patch.object(
                warmup,
                "_find_douyin_comment_send_button",
                new=AsyncMock(return_value=None),
            ),
            patch.object(warmup, "_human_delay", new=AsyncMock()),
        ):
            result = await warmup._send_comment_in_panel(page, "好看", record_id="record-1")

        self.assertIsNone(result)
        self.assertFalse(hasattr(page, "expect_timeout"))

    async def test_send_comment_does_not_click_when_target_switches_before_send(self):
        page = _FakePage()
        editor = SimpleNamespace()
        send_button = _send_button_for(page)
        with (
            patch.object(warmup, "_human_delay", new=AsyncMock()),
            patch.object(warmup, "_find_douyin_comment_editor", new=AsyncMock(return_value=editor)),
            patch.object(warmup, "_fill_douyin_comment_editor", new=AsyncMock(return_value=True)),
            patch.object(warmup, "_find_douyin_comment_send_button", new=AsyncMock(return_value=send_button)),
            patch.object(
                warmup,
                "_current_douyin_aweme_id",
                new=AsyncMock(side_effect=["1001", "9999"]),
            ),
        ):
            result = await warmup._send_comment_in_panel(
                page,
                "好看",
                record_id="pre-send-switch",
                expected_aweme_id="1001",
            )

        self.assertTrue(result["target_mismatch"])
        self.assertIn("点击发送前目标视频已切换", result["error"])
        send_button.click.assert_not_awaited()
        self.assertEqual(page.response_listener_count(), 0)


class DouyinCommentLifecyclePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.db_path = root / "database.db"
        self.pending_path = root / "douyin_comment_lifecycle_pending.jsonl"
        self.service = DouyinCommentLifecycleService(
            self.db_path,
            self.pending_path,
            replay_pending=False,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    @staticmethod
    def _record(**overrides):
        record = {
            "account_id": "account-1",
            "account_uid": "5815528166",
            "account_sec_uid": "MS4wLjAB-test",
            "account_unique_id": "yzr01",
            "cid": "7674841627068449562",
            "aweme_id": "7674583351902301641",
            "video_url": "https://www.douyin.com/video/7674583351902301641",
            "original_page_url": "https://www.douyin.com/search/test?modal_id=7674583351902301641",
            "text": "好看",
            "douyin_create_time": 1786938670,
            "status": "active",
            "warmup_record_id": "record-1",
        }
        record.update(overrides)
        return record

    def test_published_comment_is_persisted_idempotently(self):
        first = self.service.persist_published_comment(self._record())
        second = self.service.persist_published_comment(self._record(text="好看，已更新"))

        self.assertEqual(first["storage"], "database")
        self.assertEqual(second["storage"], "database")
        stored = self.service.get_comment("account-1", "7674841627068449562")
        self.assertIsNotNone(stored)
        self.assertEqual(stored["text"], "好看，已更新")
        self.assertEqual(stored["status"], "active")

        with closing(sqlite3.connect(self.db_path)) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM douyin_outbound_comments"
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_database_failure_is_queued_and_replayed(self):
        with patch.object(
            self.service,
            "_insert_record",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            result = self.service.persist_published_comment(self._record())

        self.assertEqual(result["storage"], "pending")
        self.assertTrue(self.pending_path.exists())

        replaying_service = DouyinCommentLifecycleService(
            self.db_path,
            self.pending_path,
            replay_pending=True,
        )
        stored = replaying_service.get_comment("account-1", "7674841627068449562")

        self.assertIsNotNone(stored)
        self.assertFalse(self.pending_path.exists())

    def test_delete_status_lifecycle_is_persisted(self):
        persisted = self.service.persist_published_comment(self._record())["record"]

        deleting = self.service.mark_deleting(persisted["id"])
        deleted = self.service.mark_deleted(persisted["id"])

        self.assertEqual(deleting["status"], "deleting")
        self.assertEqual(deleted["status"], "deleted")
        self.assertIsNotNone(deleted["deleted_at"])
        self.assertIsNone(deleted["last_error"])

    def test_delete_failure_is_retained_for_retry(self):
        persisted = self.service.persist_published_comment(self._record())["record"]

        failed = self.service.mark_delete_failed(persisted["id"], "DOM comment not found")
        retrying = self.service.mark_deleting(persisted["id"])

        self.assertEqual(failed["status"], "delete_failed")
        self.assertEqual(failed["last_error"], "DOM comment not found")
        self.assertEqual(retrying["status"], "deleting")

    def test_stale_deleting_record_is_recovered_for_retry(self):
        persisted = self.service.persist_published_comment(self._record())["record"]
        self.service.mark_deleting(persisted["id"])
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "UPDATE douyin_outbound_comments SET updated_at = ? WHERE id = ?",
                ("2020-01-01T00:00:00+08:00", persisted["id"]),
            )
            conn.commit()

        recovered = self.service.recover_stale_deleting(older_than_minutes=15)
        record = self.service.get_comment_by_id(persisted["id"])

        self.assertEqual(recovered, 1)
        self.assertEqual(record["status"], "delete_failed")
        self.assertIn("异常中断", record["last_error"])


class _FakeDeleteResponse:
    def __init__(
        self,
        cid="7674841627068449562",
        status_code=0,
        *,
        http_status=200,
        message="success",
    ):
        self.url = f"https://www.douyin.com/aweme/v1/web/comment/delete?cid={cid}&aid=6383"
        self.request = SimpleNamespace(method="POST")
        self.status = http_status
        self.status_code = status_code
        self.message = message

    async def json(self):
        return {"status_code": self.status_code, "msg": self.message}


class _FakeResponseInfo:
    def __init__(self, response):
        self.value = asyncio.get_running_loop().create_future()
        self.value.set_result(response)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class _FakeDeletePage:
    def __init__(self, response=None):
        self.response = response or _FakeDeleteResponse()
        self.evaluate_calls = []
        self.goto_calls = []
        self.expect_response_calls = []
        self.url = ""

    async def goto(self, url, **kwargs):
        self.goto_calls.append((url, kwargs))
        self.url = url

    async def wait_for_timeout(self, milliseconds):
        return None

    async def evaluate(self, script, arg=None):
        self.evaluate_calls.append((script, arg))
        if "保存登录信息" in script:
            return False
        if "`#tooltip_${escapedCid}`" in script:
            return True
        if "const labels = new Set(['删除评论'" in script:
            return True
        if "const dialogs = Array.from" in script and "确认删除" in script:
            return False
        return False

    def expect_response(self, predicate, *, timeout):
        self.expect_response_calls.append((predicate, timeout))
        if not predicate(self.response):
            raise AssertionError("delete response predicate rejected the exact response")
        return _FakeResponseInfo(self.response)


class DouyinCommentDeleteBrowserTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.open_panel_patcher = patch.object(
            lifecycle_browser,
            "_open_douyin_comment_panel",
            new=AsyncMock(return_value=True),
        )
        self.open_panel_patcher.start()
        self.addCleanup(self.open_panel_patcher.stop)

    async def test_login_save_prompt_prioritizes_save_before_cancel(self):
        page = _FakeDeletePage()

        handled = await lifecycle_browser._dismiss_douyin_login_save_prompt(page)

        self.assertFalse(handled)
        prompt_script = next(
            script for script, _ in page.evaluate_calls if "保存登录信息" in script
        )
        self.assertLess(prompt_script.index("=== '保存'"), prompt_script.index("=== '取消'"))

    async def test_login_save_prompt_clicks_save_with_playwright_locator(self):
        save_button = MagicMock()
        save_button.is_visible = AsyncMock(return_value=True)
        save_button.hover = AsyncMock()
        save_button.click = AsyncMock()

        cancel_button = MagicMock()
        cancel_button.is_visible = AsyncMock(return_value=True)
        cancel_button.hover = AsyncMock()
        cancel_button.click = AsyncMock()

        save_buttons = MagicMock()
        save_buttons.count = AsyncMock(return_value=1)
        save_buttons.nth = MagicMock(return_value=save_button)
        cancel_buttons = MagicMock()
        cancel_buttons.count = AsyncMock(return_value=1)
        cancel_buttons.nth = MagicMock(return_value=cancel_button)

        dialog = MagicMock()
        dialog.is_visible = AsyncMock(return_value=True)

        def get_by_role(role, *, name):
            self.assertEqual(role, "button")
            return save_buttons if name.pattern == r"^保存$" else cancel_buttons

        dialog.get_by_role.side_effect = get_by_role
        dialogs = MagicMock()
        dialogs.filter.return_value = dialogs
        dialogs.count = AsyncMock(return_value=1)
        dialogs.nth = MagicMock(return_value=dialog)

        page = MagicMock()
        page.locator.return_value = dialogs
        page.evaluate = AsyncMock(side_effect=AssertionError("locator path should handle the prompt"))

        handled = await lifecycle_browser._dismiss_douyin_login_save_prompt(page)

        self.assertTrue(handled)
        save_button.hover.assert_awaited_once()
        save_button.click.assert_awaited_once()
        cancel_button.hover.assert_not_awaited()
        cancel_button.click.assert_not_awaited()

    def test_open_urls_exclude_obsolete_iesdouyin_share_domain(self):
        urls = lifecycle_browser._build_douyin_comment_open_urls(
            {
                "aweme_id": "7674583351902301641",
                "video_url": "https://www.douyin.com/video/7674583351902301641",
            }
        )

        self.assertIn("https://www.douyin.com/video/7674583351902301641", urls)
        self.assertFalse(any("iesdouyin.com" in url for url in urls))

    def test_open_urls_prioritize_canonical_video_before_search_page(self):
        urls = lifecycle_browser._build_douyin_comment_open_urls(
            {
                "cid": "7674841627068449562",
                "aweme_id": "7674583351902301641",
                "video_url": "https://www.douyin.com/video/7674583351902301641",
                "original_page_url": (
                    "https://www.douyin.com/search/test?modal_id=7674583351902301641&type=video"
                ),
            }
        )

        self.assertEqual(
            urls[0],
            "https://www.douyin.com/video/7674583351902301641?comment_id=7674841627068449562",
        )
        self.assertIn(
            "https://www.douyin.com/video/7674583351902301641",
            urls,
        )
        self.assertIn(
            "https://www.douyin.com/search/test?modal_id=7674583351902301641&type=video&comment_id=7674841627068449562",
            urls,
        )

    async def test_delete_uses_native_ui_and_exact_cid_response(self):
        page = _FakeDeletePage()
        record = {
            "cid": "7674841627068449562",
            "video_url": "https://www.douyin.com/video/7674583351902301641",
        }

        result = await lifecycle_browser.delete_douyin_comment_from_page(page, record)

        self.assertEqual(result["status"], "deleted")
        self.assertEqual(result["cid"], "7674841627068449562")
        self.assertEqual(
            page.goto_calls[-1][0],
            "https://www.douyin.com/video/7674583351902301641?comment_id=7674841627068449562",
        )
        self.assertEqual(result["opened_url"], page.goto_calls[-1][0])
        self.assertEqual(result["delete_path"], "native_page_ui")
        self.assertEqual(result["response_url"], page.response.url)
        self.assertEqual(len(page.expect_response_calls), 1)
        self.assertEqual(page.expect_response_calls[0][1], 15000)
        scripts = "\n".join(call[0] for call in page.evaluate_calls)
        self.assertIn("tooltip_${escapedCid}", scripts)
        self.assertIn("删除评论", scripts)
        self.assertNotIn("fetch(url", scripts)

    def test_delete_does_not_build_a_signed_api_url(self):
        self.assertFalse(hasattr(lifecycle_browser, "_build_douyin_public_delete_url"))

    async def test_delete_requires_exact_cid_in_comment_dom(self):
        page = _FakeDeletePage()
        with patch.object(
            lifecycle_browser,
            "_find_comment_more_by_cid_with_scroll",
            new=AsyncMock(return_value=False),
        ), patch.object(
            lifecycle_browser,
            "_click_comment_more_by_cid",
            new=AsyncMock(return_value=False),
        ):
            with self.assertRaisesRegex(RuntimeError, "目标 CID"):
                await lifecycle_browser.delete_douyin_comment_from_page(
                    page,
                    {
                        "cid": "7674841627068449562",
                        "video_url": "https://www.douyin.com/video/7674583351902301641",
                        "text": "相同文字不能作为删除依据",
                    },
                )

    async def test_delete_reports_native_response_failure(self):
        page = _FakeDeletePage(
            _FakeDeleteResponse(
                status_code=5,
                http_status=403,
                message="登录状态失效",
            )
        )
        with self.assertRaisesRegex(RuntimeError, "登录状态失效"):
            await lifecycle_browser.delete_douyin_comment_from_page(
                page,
                {
                    "cid": "7674841627068449562",
                    "video_url": "https://www.douyin.com/video/7674583351902301641",
                },
            )

    async def test_delete_uses_public_page_urls_without_creator_center_fallback(self):
        page = _FakeDeletePage()
        record = {
            "cid": "7674841627068449562",
            "video_url": "https://www.douyin.com/video/7674583351902301641",
            "original_page_url": "https://www.douyin.com/search/test?modal_id=7674583351902301641",
            "aweme_id": "7674583351902301641",
        }

        async def goto(url, **kwargs):
            page.goto_calls.append((url, kwargs))
            if len(page.goto_calls) <= 2:
                raise RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED")
            return None

        page.goto = goto

        result = await lifecycle_browser.delete_douyin_comment_from_page(page, record)

        self.assertIn(f"comment_id={record['cid']}", page.goto_calls[0][0])
        self.assertEqual(page.goto_calls[1][0], record["video_url"])
        self.assertEqual(
            result["opened_url"],
            "https://www.douyin.com/search/test?modal_id=7674583351902301641&comment_id=7674841627068449562",
        )

    async def test_delete_never_uses_creator_center_for_outbound_comments(self):
        page = _FakeDeletePage()
        record = {
            "cid": "7674841627068449562",
            "aweme_id": "7674583351902301641",
            "video_url": "https://www.douyin.com/video/7674583351902301641",
            "_cookie_data": {"cookies": [{"name": "sessionid", "value": "x"}]},
        }

        result = await lifecycle_browser.delete_douyin_comment_from_page(page, record)

        self.assertEqual(result["delete_path"], "native_page_ui")
        self.assertEqual(result["cid"], "7674841627068449562")
        self.assertIn(f"comment_id={record['cid']}", page.goto_calls[0][0])

    async def test_delete_does_not_treat_creator_auth_failure_as_outbound_delete_failure(self):
        page = _FakeDeletePage()
        record = {
            "cid": "7674841627068449562",
            "aweme_id": "7674583351902301641",
            "video_url": "https://www.douyin.com/video/7674583351902301641",
            "_cookie_data": {"cookies": [{"name": "sessionid", "value": "expired"}]},
        }

        result = await lifecycle_browser.delete_douyin_comment_from_page(page, record)

        self.assertEqual(result["delete_path"], "native_page_ui")
        self.assertIn(f"comment_id={record['cid']}", page.goto_calls[0][0])

    def test_delete_response_rejects_other_cids_and_methods(self):
        self.assertTrue(
            lifecycle_browser._delete_response_matches(
                _FakeDeleteResponse(), "7674841627068449562"
            )
        )
        self.assertFalse(
            lifecycle_browser._delete_response_matches(
                _FakeDeleteResponse(cid="other"), "7674841627068449562"
            )
        )
        response = _FakeDeleteResponse()
        response.request.method = "GET"
        self.assertFalse(
            lifecycle_browser._delete_response_matches(response, "7674841627068449562")
        )


if __name__ == "__main__":
    unittest.main()
