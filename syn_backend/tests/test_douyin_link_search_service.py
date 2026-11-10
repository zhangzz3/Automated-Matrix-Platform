import asyncio
import importlib
import ipaddress
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

service_module = importlib.import_module("fastapi_app.services.douyin_link_search_service")
from fastapi_app.services.douyin_link_search_service import (  # noqa: E402
    ACTIVE_RUN_STATUSES,
    DouyinLinkSearchService,
    canonical_link,
    parse_douyin_link,
    parse_douyin_link_async,
)


class _FakeRaw:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    def read(self, _size=-1):
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


def _fake_response(
    *,
    status_code=200,
    url="https://www.iesdouyin.com/share/video/7078964793431870754/",
    headers=None,
    text="",
    raw=None,
    encoding="utf-8",
):
    return SimpleNamespace(
        status_code=status_code,
        url=url,
        headers=headers or {},
        text=text,
        raw=raw,
        encoding=encoding,
        close=lambda: None,
    )


class DouyinLinkParseTests(unittest.TestCase):
    def setUp(self) -> None:
        service_module._LINK_CACHE.clear()

    def test_video_link(self):
        aweme_id, kind = parse_douyin_link("https://www.douyin.com/video/7691257861309058339")
        self.assertEqual((aweme_id, kind), ("7691257861309058339", "video"))

    def test_note_link(self):
        aweme_id, kind = parse_douyin_link("https://www.douyin.com/note/7078964793431870754")
        self.assertEqual((aweme_id, kind), ("7078964793431870754", "note"))

    def test_search_modal_link(self):
        url = (
            "https://www.douyin.com/root/search/%E5%87%8F%E8%82%A5%E6%8A%8A"
            "?aid=6c9839f8-3f09-4c74-b100-f69d12291cab&modal_id=7374599275184950562&type=general"
        )
        aweme_id, kind = parse_douyin_link(url)
        self.assertEqual((aweme_id, kind), ("7374599275184950562", "video"))

    def test_modal_link_with_note_type(self):
        url = "https://www.douyin.com/discover?modal_id=7374599275184950562&type=note"
        aweme_id, kind = parse_douyin_link(url)
        self.assertEqual((aweme_id, kind), ("7374599275184950562", "note"))

    def test_plain_numeric_id(self):
        aweme_id, kind = parse_douyin_link("7691257861309058339")
        self.assertEqual((aweme_id, kind), ("7691257861309058339", "video"))

    def test_share_text_with_short_link(self):
        text = (
            "5.66 K@W.Zz 01/16 :1pm vsR:/ 等我瘦下来 我们就见面吧# 健康减脂越吃越瘦 "
            "https://v.douyin.com/cFKltrb-9rU/ 复制此链接，打开Dou音搜索，直接观看视频！"
        )
        fake = _fake_response()
        with (
            patch.object(
                service_module,
                "_resolve_host_ips",
                return_value=[ipaddress.ip_address("1.1.1.1")],
            ),
            patch.object(service_module, "_has_environment_proxy", return_value=False),
            patch.object(service_module.requests, "get", return_value=fake) as get,
        ):
            aweme_id, kind = parse_douyin_link(text)
        self.assertEqual((aweme_id, kind), ("7078964793431870754", "video"))
        get.assert_called_once()
        self.assertIn("v.douyin.com", get.call_args.args[0])

    def test_short_link_resolved_from_page_body(self):
        fake = _fake_response(
            url="https://www.iesdouyin.com/share/?region=CN",
            text='{"aweme_id":"7078964793431870754"}',
        )
        with (
            patch.object(
                service_module,
                "_resolve_host_ips",
                return_value=[ipaddress.ip_address("1.1.1.1")],
            ),
            patch.object(service_module, "_has_environment_proxy", return_value=False),
            patch.object(service_module.requests, "get", return_value=fake),
        ):
            aweme_id, kind = parse_douyin_link("https://v.douyin.com/abc123/")
        self.assertEqual((aweme_id, kind), ("7078964793431870754", "video"))

    def test_invalid_input(self):
        self.assertEqual(parse_douyin_link("完全不是链接"), ("", ""))

    def test_non_douyin_url_is_rejected_without_request(self):
        with patch.object(service_module.requests, "get") as get:
            with self.assertRaises(ValueError):
                parse_douyin_link("https://evil.example/video/123456789")
        get.assert_not_called()

    def test_local_and_metadata_urls_are_rejected_without_request(self):
        for url in (
            "http://127.0.0.1/video/123456789",
            "http://localhost/video/123456789",
            "http://169.254.169.254/latest/meta-data",
            "http://0.0.0.0/video/123456789",
            "http://192.168.1.10/video/123456789",
        ):
            with patch.object(service_module.requests, "get") as get:
                with self.assertRaises(ValueError):
                    parse_douyin_link(url)
            get.assert_not_called()

    def test_short_link_redirect_to_non_douyin_is_rejected(self):
        redirect = _fake_response(
            status_code=302,
            url="https://v.douyin.com/abc123/",
            headers={"Location": "https://evil.example/steal"},
        )
        with (
            patch.object(
                service_module,
                "_resolve_host_ips",
                return_value=[ipaddress.ip_address("1.1.1.1")],
            ),
            patch.object(service_module, "_has_environment_proxy", return_value=False),
            patch.object(service_module.requests, "get", return_value=redirect) as get,
        ):
            with self.assertRaises(ValueError):
                parse_douyin_link("https://v.douyin.com/abc123/")
        # The first hop is requested, the redirect target is rejected before a
        # second request is issued.
        get.assert_called_once()

    def test_oversized_response_body_is_rejected(self):
        too_big = b"x" * (service_module._MAX_REDIRECT_BYTES + 1024)
        fake = _fake_response(raw=_FakeRaw([too_big]))
        with (
            patch.object(
                service_module,
                "_resolve_host_ips",
                return_value=[ipaddress.ip_address("1.1.1.1")],
            ),
            patch.object(service_module, "_has_environment_proxy", return_value=False),
            patch.object(service_module.requests, "get", return_value=fake),
        ):
            with self.assertRaises(ValueError):
                parse_douyin_link("https://v.douyin.com/abc123/")

    def test_dns_resolution_to_internal_addresses_is_rejected(self):
        for address in (
            "127.0.0.1",
            "10.0.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "::1",
            "fe80::1",
        ):
            with (
                patch.object(
                    service_module,
                    "_resolve_host_ips",
                    return_value=[ipaddress.ip_address(address)],
                ),
                patch.object(
                    service_module, "_has_environment_proxy", return_value=False
                ),
                patch.object(service_module.requests, "get") as get,
            ):
                with self.assertRaises(ValueError):
                    parse_douyin_link("https://v.douyin.com/abc123/")
            get.assert_not_called()

    def test_dns_resolution_to_public_address_is_allowed(self):
        fake = _fake_response(
            url="https://www.iesdouyin.com/share/video/7078964793431870754/"
        )
        with (
            patch.object(
                service_module,
                "_resolve_host_ips",
                return_value=[ipaddress.ip_address("1.1.1.1")],
            ),
            patch.object(service_module, "_has_environment_proxy", return_value=False),
            patch.object(service_module.requests, "get", return_value=fake),
        ):
            aweme_id, kind = parse_douyin_link("https://v.douyin.com/abc123/")
        self.assertEqual((aweme_id, kind), ("7078964793431870754", "video"))

    def test_private_resolution_is_rejected_even_with_proxy(self):
        with (
            patch.object(
                service_module,
                "_resolve_host_ips",
                return_value=[ipaddress.ip_address("10.0.0.1")],
            ),
            patch.object(service_module, "_has_environment_proxy", return_value=True),
            patch.object(service_module.requests, "get") as get,
        ):
            with self.assertRaises(ValueError):
                parse_douyin_link("https://v.douyin.com/abc123/")
        get.assert_not_called()

    def test_dns_private_redirect_target_is_rejected(self):
        redirect = _fake_response(
            status_code=302,
            url="https://v.douyin.com/abc123/",
            headers={"Location": "https://safe.douyin.com/share/video/7078964793431870754/"},
        )
        resolved = [
            [ipaddress.ip_address("1.1.1.1")],
            [ipaddress.ip_address("10.0.0.1")],
        ]
        with (
            patch.object(service_module, "_resolve_host_ips", side_effect=resolved),
            patch.object(service_module, "_has_environment_proxy", return_value=False),
            patch.object(service_module.requests, "get", return_value=redirect) as get,
        ):
            with self.assertRaises(ValueError):
                parse_douyin_link("https://v.douyin.com/abc123/")
        get.assert_called_once()

    def test_invalid_scheme_is_rejected(self):
        with patch.object(service_module.requests, "get") as get:
            with self.assertRaises(ValueError):
                service_module._validate_remote_url("ftp://v.douyin.com/abc")
        get.assert_not_called()

    def test_async_parser_runs_resolution_in_thread(self):
        with patch.object(
            service_module,
            "_resolve_link_sync",
            return_value=("7078964793431870754", "video"),
        ) as resolve:
            aweme_id, kind = asyncio.run(parse_douyin_link_async("https://v.douyin.com/abc123/"))
        self.assertEqual((aweme_id, kind), ("7078964793431870754", "video"))
        resolve.assert_called_once()

    def test_canonical_links(self):
        self.assertEqual(canonical_link("123", "video"), "https://www.douyin.com/video/123")
        self.assertEqual(canonical_link("123", "note"), "https://www.douyin.com/note/123")


class _FakePage:
    def __init__(self, values, *, url="https://www.douyin.com/video/123"):
        self._values = list(values)
        self.url = url

    async def evaluate(self, _script, *_args):
        if len(self._values) > 1:
            return self._values.pop(0)
        return self._values[0]

    async def wait_for_timeout(self, _ms):
        return None

    async def goto(self, url, **_kwargs):
        self.url = url


class LinkSearchServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp())
        self.service = DouyinLinkSearchService(self.tmp_dir / "link.db")
        service_module._LINK_CACHE.clear()

    async def test_create_task_allows_empty_templates(self):
        account = {"account_id": "acc-1", "platform": "douyin", "cookie_file": "c.json"}
        with patch.object(
            service_module.cookie_manager, "get_account_by_id", return_value=account
        ), patch.object(service_module.cookie_manager, "_read_cookie_file", return_value={"cookies": []}):
            task = await self.service.create_task(
                name="browse-only",
                links=["https://www.douyin.com/video/7691257861309058339"],
                account_ids=["acc-1"],
                parallel_limit=1,
                comment_templates=[],
            )
        self.assertEqual(task["comment_template_items"], [])
        self.assertEqual(task["comment_templates"], [])

    async def test_create_task_filters_blank_template_rows(self):
        account = {"account_id": "acc-1", "platform": "douyin", "cookie_file": "c.json"}
        with patch.object(
            service_module.cookie_manager, "get_account_by_id", return_value=account
        ), patch.object(service_module.cookie_manager, "_read_cookie_file", return_value={"cookies": []}):
            task = await self.service.create_task(
                name="blank-rows",
                links=["https://www.douyin.com/video/7691257861309058339"],
                account_ids=["acc-1"],
                comment_templates=[{"text": "  ", "image_paths": []}, "  "],
            )
        self.assertEqual(task["comment_template_items"], [])

    async def test_create_task_keeps_real_templates(self):
        account = {"account_id": "acc-1", "platform": "douyin", "cookie_file": "c.json"}
        with patch.object(
            service_module.cookie_manager, "get_account_by_id", return_value=account
        ), patch.object(service_module.cookie_manager, "_read_cookie_file", return_value={"cookies": []}):
            task = await self.service.create_task(
                name="with-comment",
                links=["https://www.douyin.com/video/7691257861309058339"],
                account_ids=["acc-1"],
                comment_templates=["讲得很好😊"],
            )
        self.assertEqual([item["text"] for item in task["comment_template_items"]], ["讲得很好😊"])

    async def test_wait_page_content_note_without_video(self):
        page = _FakePage([0, 1], url="https://www.douyin.com/note/123")
        self.assertTrue(await self.service._wait_page_content(page, "note", timeout_seconds=1))

    async def test_wait_page_content_video_ready(self):
        page = _FakePage(["loading", "ready"])
        self.assertTrue(await self.service._wait_page_content(page, "video", timeout_seconds=1))

    async def test_wait_page_content_video_never_ready(self):
        page = _FakePage(["loading"])
        self.assertFalse(await self.service._wait_page_content(page, "video", timeout_seconds=0.05))

    async def test_enter_video_fails_when_video_never_ready(self):
        page = _FakePage(["ready"], url="https://www.douyin.com/video/123")
        with (
            patch.object(self.service, "_dismiss_login_dialog", new=AsyncMock()),
            patch.object(
                self.service, "_wait_page_content", new=AsyncMock(return_value=False)
            ),
        ):
            entered, error = await self.service._enter_video_from_home(
                page,
                "https://www.douyin.com/video/123",
                "123",
                0,
                0,
                "acc-1",
                AsyncMock(),
                AsyncMock(return_value="123"),
                AsyncMock(),
            )
        self.assertFalse(entered)
        self.assertIn("视频加载失败", error)

    async def test_enter_note_enters_without_video(self):
        page = _FakePage(["ready"], url="https://www.douyin.com/note/123")
        with (
            patch.object(self.service, "_dismiss_login_dialog", new=AsyncMock()),
            patch.object(
                self.service, "_wait_page_content", new=AsyncMock(return_value=True)
            ) as wait_content,
        ):
            entered, error = await self.service._enter_video_from_home(
                page,
                "https://www.douyin.com/note/123",
                "123",
                0,
                0,
                "acc-1",
                AsyncMock(),
                AsyncMock(return_value="123"),
                AsyncMock(),
            )
        self.assertTrue(entered)
        self.assertEqual(error, "")
        wait_content.assert_awaited_once()
        self.assertEqual(wait_content.await_args.args[1], "note")

    async def test_set_run_status_safe_keeps_cancelled(self):
        run_id = self.service._create_run(
            {"id": 1, "links": ["https://www.douyin.com/video/123"], "account_ids": ["acc-1"]}
        )
        self.service._set_run_status_safe(run_id, "waiting_verification")
        self.assertEqual(self.service.get_run(run_id)["status"], "waiting_verification")
        self.service._update_run(run_id, status="cancelled")
        self.service._set_run_status_safe(run_id, "running")
        self.assertEqual(self.service.get_run(run_id)["status"], "cancelled")

    async def test_comment_after_enter_reports_verification_state(self):
        run_id = self.service._create_run(
            {"id": 1, "links": ["https://www.douyin.com/video/123"], "account_ids": ["acc-1"]}
        )
        with sqlite3.connect(self.service.db_path) as conn:
            result_id = int(
                conn.execute(
                    "SELECT id FROM douyin_link_search_results WHERE run_id = ? LIMIT 1",
                    (run_id,),
                ).fetchone()[0]
            )
        observed = []

        async def fake_send(page, text, **kwargs):
            callback = kwargs.get("verification_state_callback")
            if callback:
                callback("waiting_verification")
                observed.append(self.service.get_run(run_id)["status"])
                callback("running")
            return {"record": {"cid": "cid-1"}}

        task = {"id": 1, "comment_template_items": [{"text": "很好", "image_paths": []}]}
        with (
            patch(
                "fastapi_app.api.v1.account_warmup.router._douyin_comment_verification_required",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "fastapi_app.api.v1.account_warmup.router._send_comment_in_panel",
                new=fake_send,
            ),
            patch.object(self.service, "_open_comment_tab", new=AsyncMock(return_value=True)),
            patch.object(
                self.service, "_activate_comment_composer", new=AsyncMock(return_value=True)
            ),
        ):
            status, extra = await self.service._comment_after_enter(
                _FakePage(["ready"]), task, "123", "acc-1", run_id, result_id
            )
        self.assertEqual(status, "sent")
        self.assertEqual(extra["cid"], "cid-1")
        self.assertEqual(observed, ["waiting_verification"])
        self.assertEqual(self.service.get_run(run_id)["status"], "running")

    def _seed_task(self, *, status: str = "ready") -> int:
        now = "2026-11-07T00:00:00+08:00"
        with sqlite3.connect(self.service.db_path) as conn:
            cursor = conn.execute(
                "INSERT INTO douyin_link_search_tasks "
                "(name, links_json, account_ids_json, comment_templates_json, "
                "parallel_limit, status, created_at, updated_at) "
                "VALUES (?, ?, ?, '[]', 1, ?, ?, ?)",
                (
                    "seed",
                    json.dumps(["https://www.douyin.com/video/123"]),
                    json.dumps(["acc-1"]),
                    status,
                    now,
                    now,
                ),
            )
            conn.commit()
            return int(cursor.lastrowid)

    def _seed_run(self, task_id: int, *, status: str = "running") -> int:
        task = self.service.get_task(task_id)
        run_id = self.service._create_run(
            {"id": task_id, "links": task["links"], "account_ids": task["account_ids"]}
        )
        self.service._update_run(run_id, status=status)
        return run_id

    async def test_delete_task_rejects_waiting_verification(self):
        task_id = self._seed_task(status="ready")
        run_id = self._seed_run(task_id, status="waiting_verification")
        with self.assertRaises(ValueError) as ctx:
            self.service.delete_task(task_id)
        self.assertIn("等待人工验证", str(ctx.exception))
        # stop then delete must succeed.
        await self.service.stop_run(run_id)
        self.service.delete_task(task_id)
        with self.assertRaises(ValueError):
            self.service.get_task(task_id)

    async def test_stop_waiting_verification_keeps_cancelled(self):
        task_id = self._seed_task(status="running")
        run_id = self._seed_run(task_id, status="waiting_verification")
        run = await self.service.stop_run(run_id)
        self.assertEqual(run["status"], "cancelled")
        # Verification callback must not revive a cancelled run.
        self.service._set_run_status_safe(run_id, "running")
        self.assertEqual(self.service.get_run(run_id)["status"], "cancelled")

    async def test_cancelled_run_is_not_marked_completed_on_finalize(self):
        task_id = self._seed_task(status="running")
        run_id = self._seed_run(task_id, status="cancelled")
        real_service = importlib.import_module(
            "fastapi_app.services.douyin_search_outreach_service"
        ).douyin_search_outreach_service
        with patch.object(real_service, "_account", side_effect=ValueError("no account")):
            await self.service._execute_run(task_id, run_id)
        self.assertEqual(self.service.get_run(run_id)["status"], "cancelled")

    async def test_completed_task_can_be_deleted(self):
        task_id = self._seed_task(status="ready")
        self._seed_run(task_id, status="completed")
        self.service.delete_task(task_id)
        with self.assertRaises(ValueError):
            self.service.get_task(task_id)

    async def test_task_counts_breakdown(self):
        task_id = self._seed_task(status="ready")
        run_id = self._seed_run(task_id, status="running")
        with sqlite3.connect(self.service.db_path) as conn:
            rows = conn.execute(
                "SELECT id FROM douyin_link_search_results WHERE run_id = ? ORDER BY id",
                (run_id,),
            ).fetchall()
            result_id = rows[0][0]

            def counts():
                conn.commit()
                return self.service.get_task(task_id)

            conn.execute(
                "UPDATE douyin_link_search_results SET status = 'entered' WHERE id = ?",
                (result_id,),
            )
            task = counts()
            self.assertEqual(task["total_entered"], 1)
            self.assertEqual(task["total_success"], 1)
            self.assertEqual(task["total_sent"], 0)
            self.assertEqual(task["total_failed"], 0)

            conn.execute(
                "UPDATE douyin_link_search_results SET status = 'sent' WHERE id = ?",
                (result_id,),
            )
            task = counts()
            self.assertEqual(task["total_sent"], 1)
            self.assertEqual(task["total_success"], 1)

            conn.execute(
                "UPDATE douyin_link_search_results SET status = 'unconfirmed' WHERE id = ?",
                (result_id,),
            )
            task = counts()
            self.assertEqual(task["total_unconfirmed"], 1)
            self.assertEqual(task["total_success"], 1)

            conn.execute(
                "UPDATE douyin_link_search_results SET status = 'failed' WHERE id = ?",
                (result_id,),
            )
            task = counts()
            self.assertEqual(task["total_success"], 0)
            self.assertEqual(task["total_failed"], 1)
            self.assertEqual(task["total_entered"], 0)
            self.assertEqual(task["total_sent"], 0)
            self.assertEqual(task["total_unconfirmed"], 0)

    async def test_recover_interrupted_runs(self):
        task_id = self._seed_task(status="running")
        run_id = self._seed_run(task_id, status="running")
        completed_task = self._seed_task(status="ready")
        completed_run = self._seed_run(completed_task, status="completed")
        recovered = self.service.recover_interrupted_runs()
        self.assertEqual(recovered, 1)
        run = self.service.get_run(run_id)
        self.assertEqual(run["status"], "failed")
        self.assertIn("服务重启", str(run["stopped_reason"]))
        self.assertEqual(run["success_count"], 0)
        self.assertEqual(run["failed_count"], 1)
        self.assertEqual(self.service.get_task(task_id)["status"], "failed")
        with sqlite3.connect(self.service.db_path) as conn:
            pending = conn.execute(
                "SELECT status FROM douyin_link_search_results WHERE run_id = ?",
                (run_id,),
            ).fetchall()
        self.assertTrue(all(row[0] == "failed" for row in pending))
        self.assertEqual(self.service.get_run(completed_run)["status"], "completed")
        self.assertEqual(self.service.recover_interrupted_runs(), 0)

    async def test_browser_launch_is_staggered(self):
        launch_lock = asyncio.Lock()
        launch_state = [0]
        opened = []

        class FakeSearchService:
            async def _open_warmup_browser(self, account, *, run_id):
                opened.append(account["account_id"])
                return "pw", "browser", "context", {}, ""

        with (
            patch.object(service_module.random, "uniform", return_value=25.0) as uniform,
            patch.object(service_module.asyncio, "sleep", new=AsyncMock()) as sleep,
        ):
            await self.service._open_browser_staggered(
                {"account_id": "a"},
                1,
                FakeSearchService(),
                account_id="a",
                launch_lock=launch_lock,
                launch_state=launch_state,
            )
            self.assertEqual(sleep.await_count, 0)
            await self.service._open_browser_staggered(
                {"account_id": "b"},
                1,
                FakeSearchService(),
                account_id="b",
                launch_lock=launch_lock,
                launch_state=launch_state,
            )
        sleep.assert_awaited_once_with(25.0)
        uniform.assert_called_once_with(20.0, 30.0)
        self.assertEqual(opened, ["a", "b"])
        self.assertEqual(launch_state, [2])

    async def test_create_task_parses_links_with_duplicates_and_context(self):
        account = {"account_id": "acc-1", "platform": "douyin", "cookie_file": "c.json"}
        parsed = {
            "https://www.douyin.com/video/111": ("111", "video"),
            "https://www.douyin.com/video/222": ("222", "note"),
        }

        async def fake_parse(raw):
            return parsed[raw]

        with (
            patch.object(service_module.cookie_manager, "get_account_by_id", return_value=account),
            patch.object(
                service_module.cookie_manager, "_read_cookie_file", return_value={"cookies": []}
            ),
            patch.object(service_module, "parse_douyin_link_async", new=fake_parse),
        ):
            task = await self.service.create_task(
                name="dedupe",
                links=[
                    "https://www.douyin.com/video/111",
                    "https://www.douyin.com/video/222",
                    "https://www.douyin.com/video/111",
                ],
                account_ids=["acc-1"],
            )
        self.assertEqual(
            task["links"],
            ["https://www.douyin.com/video/111", "https://www.douyin.com/note/222"],
        )

    async def test_create_task_reports_offending_link(self):
        account = {"account_id": "acc-1", "platform": "douyin", "cookie_file": "c.json"}

        async def fake_parse(raw):
            raise ValueError("短链接解析失败：未找到作品 ID")

        with (
            patch.object(service_module.cookie_manager, "get_account_by_id", return_value=account),
            patch.object(
                service_module.cookie_manager, "_read_cookie_file", return_value={"cookies": []}
            ),
            patch.object(service_module, "parse_douyin_link_async", new=fake_parse),
        ):
            with self.assertRaises(ValueError) as ctx:
                await self.service.create_task(
                    name="bad-link",
                    links=["https://v.douyin.com/bad/"],
                    account_ids=["acc-1"],
                )
        self.assertIn("https://v.douyin.com/bad/", str(ctx.exception))


class RouterErrorHandlingTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_task_internal_error_is_logged_and_generic(self):
        router_module = importlib.import_module("fastapi_app.api.v1.douyin_link_search.router")
        with (
            patch.object(
                router_module.douyin_link_search_service,
                "start_task",
                new=AsyncMock(side_effect=RuntimeError("secret C:\\data\\db.sqlite")),
            ),
            patch.object(router_module, "logger") as mock_logger,
        ):
            with self.assertRaises(HTTPException) as ctx:
                await router_module.run_task(1)
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(ctx.exception.detail, "链接搜索任务启动失败，请查看服务日志")
        self.assertNotIn("secret", ctx.exception.detail)
        mock_logger.exception.assert_called_once()


if __name__ == "__main__":
    unittest.main()
