import asyncio
from contextlib import contextmanager
from pathlib import Path
import threading
from unittest.mock import AsyncMock, Mock

import pytest

from fastapi_app.core import capacity
from fastapi_app.tasks.concurrency_controller import ConcurrencyController
from fastapi_app.tasks.task_state_manager import TaskStateManager
from myUtils import cancellation


@pytest.mark.parametrize("marker_written, current_status, outcome", [
    (False, "running", None),
    (True, "running", "requested"),
    (True, "pending", "cancelled"),
])
def test_cancel_request_preserves_worker_ownership(
    monkeypatch, marker_written, current_status, outcome,
):
    from fastapi_app.tasks.celery_app import celery_app

    manager = TaskStateManager.__new__(TaskStateManager)
    manager.get_task_state = Mock(return_value={"status": current_status})
    manager.update_task_state = Mock(return_value=True)
    revoke = Mock()
    monkeypatch.setattr(celery_app.control, "revoke", revoke)
    monkeypatch.setattr(cancellation, "request_cancel", lambda _: marker_written)

    assert manager.cancel_task("test", current_status="pending") == outcome
    if outcome == "cancelled":
        revoke.assert_called_once_with("test", terminate=False)
        assert manager.update_task_state.call_args.kwargs["status"] == "cancelled"
    else:
        revoke.assert_not_called()
        manager.update_task_state.assert_not_called()


def test_publish_worker_acknowledges_cancellation_after_releasing_lease(monkeypatch):
    from fastapi_app.tasks import publish_tasks
    from myUtils.batch_publish_service import BatchPublishService

    locked = False
    status_changes = Mock()
    upload = AsyncMock(side_effect=cancellation.TaskCancelled("test", "提交前"))

    @contextmanager
    def lease(**kwargs):
        nonlocal locked
        assert kwargs["account_id"] == "shared"
        locked = True
        try:
            yield
        finally:
            locked = False

    def save(*_args, **kwargs):
        assert not locked
        assert kwargs["status"] == "cancelled"

    monkeypatch.setattr(cancellation, "is_cancelled", lambda _: False)
    monkeypatch.setattr(BatchPublishService, "handle_single_publish", upload)
    monkeypatch.setattr(publish_tasks.concurrency_controller, "acquire", lease)
    monkeypatch.setattr(publish_tasks.task_state_manager, "update_task_state", status_changes)
    monkeypatch.setattr(publish_tasks.CallbackTask, "_save_to_publish_tasks", save)
    manual_handler = Mock()
    monkeypatch.setattr(publish_tasks, "_save_to_manual_tasks", manual_handler)
    data = {"platform": 3, "account_id": "shared"}
    task = publish_tasks.publish_single_task
    task.push_request(id="test")
    try:
        assert task.run(data)["status"] == "cancelled"
    finally:
        task.pop_request()
    upload.assert_awaited_once_with(data, task_id="test")
    assert [call.kwargs["status"] for call in status_changes.call_args_list] == ["running", "cancelled"]
    manual_handler.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_history_uses_the_worker_id_and_keeps_running_status(monkeypatch):
    from importlib import import_module
    from fastapi import HTTPException
    from fastapi_app.tasks.task_state_manager import task_state_manager

    router = import_module("fastapi_app.api.v1.tasks.router")
    monkeypatch.setattr(task_state_manager, "get_task_state", lambda _: None)
    monkeypatch.setattr(router, "_get_publish_task_history", lambda _: {
        "status": "running",
        "celery_task_id": "worker-uuid",
    })
    history_update = Mock()
    cancel = Mock(return_value="requested")
    monkeypatch.setattr(router, "_update_publish_task_history_status", history_update)
    monkeypatch.setattr(task_state_manager, "cancel_task", cancel)

    result = await router.task_cancel("history-id", Mock(), force=False)
    assert result["status"] == "cancel_requested"
    cancel.assert_called_once_with("worker-uuid", current_status="running")
    history_update.assert_not_called()

    cancel.return_value = None
    with pytest.raises(HTTPException) as error:
        await router.task_cancel("history-id", Mock(), force=False)
    assert error.value.status_code == 503
    history_update.assert_not_called()


def _controller(config):
    controller = ConcurrencyController.__new__(ConcurrencyController)
    controller.redis = object()
    controller.semaphore_prefix = "test:"
    controller._get_config = lambda: {"timeout": 1800, **config}
    controller._record_stats = lambda *args: None
    controller.capacity_probe_active = lambda: False
    return controller


@pytest.mark.asyncio
async def test_cancelled_redis_acquisition_releases_late_token():
    controller = _controller({"global_max": 0})
    acquiring = threading.Event()
    reply = threading.Event()
    released = threading.Event()
    held = set()

    def acquire(key, _limit, token, _ttl, _owner):
        acquiring.set()
        assert reply.wait(5)
        held.add((key, token))
        return True

    def release(key, token):
        held.remove((key, token))
        released.set()

    controller._acquire_semaphore = acquire
    controller._release_semaphore = release

    async def run():
        async with controller.acquire_async(account_id="shared"):
            pytest.fail("Cancelled operation entered the browser phase")

    task = asyncio.create_task(run())
    try:
        assert await asyncio.to_thread(acquiring.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        reply.set()
    assert await asyncio.to_thread(released.wait, 3)
    assert not held


@pytest.mark.asyncio
async def test_warmup_waits_for_global_capacity_without_consuming_retry(
    monkeypatch, tmp_path,
):
    from importlib import import_module

    router = import_module("fastapi_app.api.v1.account_warmup.router")
    controller = _controller({"global_max": 1})
    global_seen = threading.Event()
    available = threading.Event()
    ran = AsyncMock()
    attempts = Mock()
    acquired = []

    def acquire(key, _limit, _token, _ttl, _owner):
        if key == "global":
            global_seen.set()
            if not available.is_set():
                return False
        acquired.append(key)
        return True

    controller._acquire_semaphore = acquire
    controller._release_semaphore = lambda key, _: acquired.remove(key)
    monkeypatch.setattr(router, "concurrency_controller", controller)
    monkeypatch.setattr(router, "_warmup_lock_identity", lambda _: ("douyin", "shared"))
    monkeypatch.setattr(router, "_record_status", lambda _: "queued")
    monkeypatch.setattr(router, "_execute_warmup_record", ran)
    monkeypatch.setattr(router, "_increment_warmup_attempt", attempts)
    monkeypatch.setattr(router, "_refresh_warmup_queue_metadata", Mock())
    monkeypatch.setattr(router, "_notify_warmup_dispatcher", Mock())

    task = asyncio.create_task(router._run_warmup_queue_item("capacity-wait"))
    try:
        assert await asyncio.to_thread(global_seen.wait, 3)
        ran.assert_not_awaited()
        attempts.assert_not_called()
        assert not acquired
        available.set()
        await asyncio.wait_for(task, timeout=3)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    ran.assert_awaited_once()
    attempts.assert_called_once()
    assert not acquired


def test_capacity_drops_on_first_low_memory_sample(monkeypatch):
    # 新口径：usable = 可用内存 − 产品预留；建议值 = usable ÷ 每账号预算（不再乘安全系数）
    monkeypatch.setenv("SYNAPSE_MEMORY_PER_ACCOUNT_MB", "600")
    monkeypatch.setenv("SYNAPSE_MEMORY_RESERVED_MB", "4096")
    monkeypatch.setenv("SYNAPSE_MAX_CONCURRENT_ACCOUNTS", "20")
    now = [1000]
    available = [14000]
    monkeypatch.setattr(capacity.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(capacity, "_memory_mb", lambda: (16384, available[0]))
    capacity.reset_cache()
    try:
        assert capacity.recommended_concurrent_accounts() == 16
        available[0] = 1550  # 可用内存低于预留 -> 只能 1 个
        assert capacity.recommended_concurrent_accounts() == 1
        available[0] = 14000  # 内存恢复，但仍在观察期内，不上调
        assert capacity.recommended_concurrent_accounts() == 1
        now[0] += 60  # 稳定 60 秒后才允许上调
        assert capacity.recommended_concurrent_accounts() == 16
    finally:
        capacity.reset_cache()


def test_global_budget_keeps_independent_publish_safety_floor(monkeypatch, tmp_path):
    monkeypatch.setenv("SYNAPSE_SHARED_BROWSER", "1")
    monkeypatch.setenv("SYNAPSE_CAPACITY_PROBE_FILE", str(tmp_path / "probe.json"))
    capacity.save_probe(200, samples=3)
    capacity.reset_cache()
    try:
        info = capacity.evaluate()
        assert info["per_account_mb"] >= 600
        assert info["budget_source"] == "probe_safe_floor"
    finally:
        capacity.reset_cache()


def test_browser_path_uses_runtime_config_when_env_path_is_stale(monkeypatch, tmp_path):
    runtime_browser = tmp_path / "runtime" / "chrome.exe"
    runtime_browser.parent.mkdir()
    runtime_browser.write_bytes(b"browser")
    monkeypatch.setenv("SYNAPSE_BROWSER_EXE", str(tmp_path / "missing" / "chrome.exe"))
    monkeypatch.setattr("config.conf.LOCAL_CHROME_PATH", str(runtime_browser))
    assert capacity._browser_exe() == str(runtime_browser.resolve()).lower()


def test_capacity_probe_lock_blocks_new_leases():
    from fastapi_app.tasks.concurrency_controller import ConcurrencyController

    class FakeRedis:
        def __init__(self):
            self.value = None

        def set(self, key, value, nx=False, ex=None):
            if nx and self.value is not None:
                return False
            self.value = value
            return True

        def exists(self, key):
            return int(self.value is not None)

        def eval(self, script, _keys, _key, token):
            if self.value == token:
                self.value = None
                return 1
            return 0

    controller = ConcurrencyController.__new__(ConcurrencyController)
    controller.redis = FakeRedis()
    controller.semaphore_prefix = "review:"
    controller._get_config = lambda: {"enabled": True, "global_max": 0, "account_max": 1, "timeout": 30}
    token = controller.acquire_capacity_probe_lock()
    assert token
    with pytest.raises(Exception, match="测速"):
        with controller.acquire(account_id="probe-blocked"):
            pass
    controller.release_capacity_probe_lock(token)
    assert not controller.capacity_probe_active()


@pytest.mark.asyncio
async def test_douyin_cancel_after_button_becomes_enabled(monkeypatch):
    from platforms.douyin.upload import DouyinUpload

    uploader = DouyinUpload()
    cancelled = False
    monkeypatch.setattr(cancellation, "is_cancelled", lambda _: cancelled)
    monkeypatch.setattr(uploader, "_dismiss_blocking_overlays", AsyncMock())
    monkeypatch.setattr(uploader, "_handle_verification_if_present", AsyncMock(return_value=False))
    button = Mock(count=AsyncMock(return_value=1), is_visible=AsyncMock(return_value=True), click=AsyncMock())

    async def enabled():
        nonlocal cancelled
        cancelled = True
        return True

    button.is_enabled = enabled
    page = Mock()
    page.get_by_role.return_value.first = button
    with pytest.raises(cancellation.TaskCancelled):
        await uploader._publish_video(page, task_id="publish-me")
    button.click.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_browser_survives_first_caller_stopping(monkeypatch):
    from config.conf import LOCAL_CHROME_PATH
    from myUtils.browser_pool import browser_pool
    from myUtils.playwright_context_factory import create_context_with_policy
    from utils.playwright_provider import async_playwright

    if not LOCAL_CHROME_PATH or not Path(LOCAL_CHROME_PATH).is_file():
        pytest.skip("Local Chromium required")
    monkeypatch.setenv("SYNAPSE_SHARED_BROWSER", "1")
    browser_pool.setup_loop()
    try:
        async with async_playwright() as second:
            async with async_playwright() as first:
                options = {
                    "platform": "douyin",
                    "account_id": None,
                    "headless": True,
                    "force_ephemeral": True,
                    "allow_shared_browser": True,
                    "launch_kwargs": {"executable_path": LOCAL_CHROME_PATH},
                }
                a, context_a, _, _ = await create_context_with_policy(first, **options)
                b, context_b, _, _ = await create_context_with_policy(second, **options)
                assert browser_pool.stats()["browsers"] == 1
                await context_a.add_cookies([{"url": "https://example.test", "name": "test", "value": "A"}])
                assert not await context_b.cookies("https://example.test")
                await context_a.close()
                await a.close()
            page = await context_b.new_page()
            assert await page.evaluate("6 * 7") == 42
            await context_b.close()
            await b.close()
        await browser_pool.close_all()
        assert not b.is_connected()
    finally:
        await browser_pool.close_all()


@pytest.mark.asyncio
async def test_pooled_outbound_check_inherits_the_account_proxy(monkeypatch):
    from config.conf import LOCAL_CHROME_PATH
    from myUtils.browser_pool import browser_pool
    from myUtils.playwright_context_factory import create_context_with_policy
    from utils.playwright_provider import async_playwright

    if not LOCAL_CHROME_PATH or not Path(LOCAL_CHROME_PATH).is_file():
        pytest.skip("Local Chromium required")
    monkeypatch.setenv("SYNAPSE_SHARED_BROWSER", "1")
    browser_pool.setup_loop()

    async def proxy(reader, writer):
        try:
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            if headers.startswith(b"GET http://test.invalid/"):
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\nvia-proxy")
                await writer.drain()
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()

    try:
        async with await asyncio.start_server(proxy, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            async with async_playwright() as caller:
                browser, context, _, _ = await create_context_with_policy(
                    caller,
                    platform="douyin",
                    account_id=None,
                    headless=True,
                    allow_shared_browser=True,
                    force_ephemeral=True,
                    ignore_policy_proxy=True,
                    launch_kwargs={
                        "executable_path": LOCAL_CHROME_PATH,
                        "proxy": {"server": f"http://127.0.0.1:{port}"},
                    },
                )
                assert browser.is_shared_browser
                try:
                    # The warmup outbound check creates another context without proxy kwargs.
                    verification_context = await browser.new_context()
                    try:
                        page = await verification_context.new_page()
                        await page.goto("http://test.invalid/", timeout=8000)
                        assert await page.locator("body").inner_text() == "via-proxy"
                    finally:
                        await verification_context.close()
                finally:
                    await context.close()
                    await browser.close()
    finally:
        await browser_pool.close_all()
