import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from importlib import import_module
import sqlite3
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from fastapi_app.core.timezone_utils import BEIJING_TZ
from fastapi_app.services import outreach_scheduler
from fastapi_app.services.douyin_link_search_service import DouyinLinkSearchService
from fastapi_app.services.douyin_search_outreach_service import DouyinSearchOutreachService
from fastapi_app.tasks.concurrency_controller import AccountBusy


def _seed_task(service, account_id="account-1"):
    with sqlite3.connect(service.db_path) as conn:
        if isinstance(service, DouyinLinkSearchService):
            args = ("定时测试", '["https://www.douyin.com/video/123"]', f'["{account_id}"]', "test", "test")
            cursor = conn.execute(
                "INSERT INTO douyin_link_search_tasks (name, links_json, account_ids_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)", args,
            )
        else:
            args = ("定时测试", account_id, '["关键词"]', '["测试文案"]', "test", "test")
            cursor = conn.execute(
                "INSERT INTO douyin_search_outreach_tasks "
                "(name, account_id, keywords_json, comment_templates_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)", args,
            )
        return cursor.lastrowid


@pytest.fixture
def clock(monkeypatch):
    current = [BEIJING_TZ.localize(datetime(2026, 11, 21, 18, 0))]
    monkeypatch.setattr(outreach_scheduler, "now_beijing", lambda: current[0])
    return current


@pytest.fixture(autouse=True)
def isolated_account_locks(monkeypatch):
    held = set()

    @asynccontextmanager
    async def acquire(*, account_id, **_kwargs):
        if account_id in held:
            raise AccountBusy("该账号已有任务正在运行", account_id=account_id)
        held.add(account_id)
        try:
            yield
        finally:
            held.remove(account_id)

    monkeypatch.setattr(outreach_scheduler.concurrency_controller, "acquire_async", acquire)


def _mock_browser(monkeypatch, service):
    execute = AsyncMock()
    monkeypatch.setattr(service, "_execute_run", execute)
    if isinstance(service, DouyinSearchOutreachService):
        monkeypatch.setattr(service, "_account", lambda _: {})
    return execute


@pytest.mark.asyncio
@pytest.mark.parametrize("service_type", [DouyinLinkSearchService, DouyinSearchOutreachService])
async def test_schedule_persists_across_restart_and_starts_once(tmp_path, monkeypatch, clock, service_type):
    path = tmp_path / "schedule.db"
    service = service_type(path)
    task_id = _seed_task(service)
    future = clock[0] + timedelta(hours=1)
    with pytest.raises(ValueError, match="将来"):
        service.set_scheduled_start(task_id, clock[0])
    service.set_scheduled_start(task_id, future)

    restarted = service_type(path)
    execute = _mock_browser(monkeypatch, restarted)
    await restarted.dispatch_due_starts()
    assert restarted.list_runs(task_id)["total"] == 0
    with pytest.raises(ValueError, match="已有定时计划"):
        await restarted.start_task(task_id)

    clock[0] = future + timedelta(minutes=3)
    await asyncio.gather(restarted.dispatch_due_starts(), restarted.dispatch_due_starts())
    await asyncio.sleep(0)
    await restarted.dispatch_due_starts()
    task = restarted.get_task(task_id)
    assert task["scheduled_at"] is None
    assert task["schedule_error"] is None
    assert restarted.list_runs(task_id)["total"] == 1
    execute.assert_awaited_once_with(task_id, task["last_run_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("service_type", [DouyinLinkSearchService, DouyinSearchOutreachService])
async def test_changed_or_cancelled_schedule_does_not_start(tmp_path, monkeypatch, clock, service_type):
    service = service_type(tmp_path / "schedule.db")
    task_id = _seed_task(service)
    execute = _mock_browser(monkeypatch, service)
    future = clock[0] + timedelta(hours=1)
    old = service.set_scheduled_start(task_id, future)["scheduled_at"]
    service.set_scheduled_start(task_id, future + timedelta(hours=1))
    clock[0] = future
    with pytest.raises(ValueError, match="已变更"):
        await service.start_task(task_id, scheduled_at=old)
    service.set_scheduled_start(task_id, None)
    clock[0] += timedelta(hours=2)
    await service.dispatch_due_starts()
    assert service.list_runs(task_id)["total"] == 0
    execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("running_type, scheduled_type", [
    (DouyinLinkSearchService, DouyinLinkSearchService),
    (DouyinSearchOutreachService, DouyinLinkSearchService),
    (DouyinLinkSearchService, DouyinSearchOutreachService),
    (DouyinSearchOutreachService, DouyinSearchOutreachService),
])
async def test_due_start_waits_for_the_same_account_and_starts_once(
    tmp_path, monkeypatch, clock, running_type, scheduled_type,
):
    path = tmp_path / "schedule.db"
    running = running_type(path)
    scheduled = scheduled_type(path)
    running_id, scheduled_id = _seed_task(running), _seed_task(scheduled)
    other_id = _seed_task(scheduled, "account-2")
    active = _mock_browser(monkeypatch, running)
    keep_running = asyncio.Event()
    async def wait_for_stop(*_args):
        await keep_running.wait()

    active.side_effect = wait_for_stop
    execute = _mock_browser(monkeypatch, scheduled)
    active_run = (await running.start_task(running_id))["run"]

    future = clock[0] + timedelta(minutes=15)
    at = scheduled.set_scheduled_start(scheduled_id, future)["scheduled_at"]
    scheduled.set_scheduled_start(other_id, future)
    clock[0] = future
    await scheduled.dispatch_due_starts()
    await asyncio.sleep(0)
    waiting = scheduled.get_task(scheduled_id)
    assert waiting["scheduled_at"] == at
    assert waiting["schedule_error"] is None
    assert "正在运行" in waiting["schedule_wait_reason"]
    assert scheduled.list_runs(scheduled_id)["total"] == 0
    execute.assert_awaited_once_with(other_id, scheduled.get_task(other_id)["last_run_id"])

    await scheduled.dispatch_due_starts()
    assert scheduled.list_runs(scheduled_id)["total"] == 0

    await running.stop_run(active_run["id"])
    restarted = scheduled_type(path)
    execute_after_restart = _mock_browser(monkeypatch, restarted)
    assert restarted.get_task(scheduled_id)["schedule_wait_reason"] == waiting["schedule_wait_reason"]
    await asyncio.gather(restarted.dispatch_due_starts(), restarted.dispatch_due_starts())
    await asyncio.sleep(0)
    task = restarted.get_task(scheduled_id)
    assert task["scheduled_at"] is None
    assert task["schedule_wait_reason"] is None
    assert task["schedule_error"] is None
    assert restarted.list_runs(scheduled_id)["total"] == 1
    execute_after_restart.assert_awaited_once_with(scheduled_id, task["last_run_id"])


@pytest.mark.asyncio
async def test_due_start_stays_waiting_during_browser_cleanup_and_can_be_cancelled(
    tmp_path, monkeypatch, clock,
):
    service = DouyinLinkSearchService(tmp_path / "schedule.db")
    routes = import_module("fastapi_app.api.v1.douyin_link_search.router")
    monkeypatch.setattr(routes, "douyin_link_search_service", service)
    app = FastAPI()
    app.include_router(routes.router)
    active_id, waiting_id = _seed_task(service), _seed_task(service)
    execute = _mock_browser(monkeypatch, service)
    active_run = (await service.start_task(active_id))["run"]
    await asyncio.sleep(0)
    cleanup_started = asyncio.Event()
    cleanup_finished = asyncio.Event()

    async def close_browsers(_):
        cleanup_started.set()
        await cleanup_finished.wait()

    monkeypatch.setattr(service, "_close_kept_browsers", close_browsers)
    future = clock[0] + timedelta(minutes=15)
    service.set_scheduled_start(waiting_id, future)
    clock[0] = future
    stopping = asyncio.create_task(service.stop_run(active_run["id"]))
    await asyncio.wait_for(cleanup_started.wait(), timeout=2)
    try:
        await service.dispatch_due_starts()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            task_path = f"/douyin-link-search/tasks/{waiting_id}"
            waiting = await client.get(task_path)
            assert waiting.status_code == 200
            assert waiting.json()["data"]["task"]["schedule_wait_reason"]
            response = await client.post(f"{task_path}/schedule", json={"scheduled_at": None})
            assert response.status_code == 200
            cancelled = response.json()["data"]["task"]
            assert cancelled["scheduled_at"] is None
            assert cancelled["schedule_wait_reason"] is None
    finally:
        cleanup_finished.set()
        await stopping
    await service.dispatch_due_starts()
    assert service.list_runs(waiting_id)["total"] == 0
    execute.assert_awaited_once_with(active_id, active_run["id"])


@pytest.mark.asyncio
async def test_due_start_with_validation_error_is_marked_failed(tmp_path, monkeypatch, clock):
    service = DouyinSearchOutreachService(tmp_path / "schedule.db")
    task_id = _seed_task(service)
    execute = _mock_browser(monkeypatch, service)
    monkeypatch.setattr(service, "_daily_sent_count", lambda _: 1000)
    future = clock[0] + timedelta(minutes=15)
    service.set_scheduled_start(task_id, future)
    clock[0] = future
    await service.dispatch_due_starts()
    task = service.get_task(task_id)
    assert task["scheduled_at"] is None
    assert task["schedule_wait_reason"] is None
    assert "每日最多发送" in task["schedule_error"]
    execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("service_type", [DouyinLinkSearchService, DouyinSearchOutreachService])
async def test_due_start_waits_for_publish_lease_and_releases_after_execution(
    tmp_path, monkeypatch, clock, service_type,
):
    service = service_type(tmp_path / "schedule.db")
    task_id = _seed_task(service)
    blocker = {"account-1"}
    executed = asyncio.Event()
    finish = asyncio.Event()
    released = asyncio.Event()
    mock = _mock_browser(monkeypatch, service)

    async def run(_task_id, _run_id):
        assert "account-1" in blocker
        executed.set()
        await finish.wait()
        assert "account-1" in blocker

    mock.side_effect = run

    @asynccontextmanager
    async def acquire(*, account_id, account_only, **_kwargs):
        assert account_only
        if account_id in blocker:
            raise AccountBusy("该账号正在运行中（发布任务）", account_id=account_id)
        blocker.add(account_id)
        try:
            yield
        finally:
            blocker.remove(account_id)
            released.set()

    monkeypatch.setattr(outreach_scheduler.concurrency_controller, "acquire_async", acquire)
    future = clock[0] + timedelta(minutes=15)
    service.set_scheduled_start(task_id, future)
    clock[0] = future
    await service.dispatch_due_starts()
    assert "发布任务" in service.get_task(task_id)["schedule_wait_reason"]
    assert service.list_runs(task_id)["total"] == 0

    blocker.clear()
    try:
        await asyncio.gather(service.dispatch_due_starts(), service.dispatch_due_starts())
        await asyncio.wait_for(executed.wait(), 2)
        assert service.get_task(task_id)["schedule_wait_reason"] is None
        assert service.list_runs(task_id)["total"] == 1
        assert not released.is_set()
    finally:
        finish.set()
    await asyncio.wait_for(released.wait(), 2)
    mock.assert_awaited_once()
