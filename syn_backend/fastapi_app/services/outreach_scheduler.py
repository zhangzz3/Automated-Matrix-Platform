"""Persist and dispatch one-time starts for the two Douyin outreach modules."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, closing
from datetime import datetime
import json

from loguru import logger
from pydantic import AwareDatetime, BaseModel

from fastapi_app.core.timezone_utils import BEIJING_TZ, now_beijing, now_beijing_iso
from fastapi_app.tasks.concurrency_controller import AccountBusy, concurrency_controller


ACTIVE_STATUSES = ("queued", "running", "waiting_verification")


class OutreachAccountBusyError(ValueError):
    """The selected accounts are still running another outreach task."""


class OutreachScheduleRequest(BaseModel):
    scheduled_at: AwareDatetime | None


class ScheduledOutreach:
    task_table: str

    @asynccontextmanager
    async def _account_leases(self, account_ids):
        async with AsyncExitStack() as leases:
            try:
                for account_id in sorted(set(account_ids)):
                    await leases.enter_async_context(concurrency_controller.acquire_async(
                        platform="douyin", account_id=account_id, task_type="outreach", account_only=True,
                    ))
            except AccountBusy as exc:
                raise OutreachAccountBusyError(str(exc)) from exc
            yield

    async def _start_with_account_leases(self, account_ids, prepare, execute):
        """Keep the account leases from run creation through browser cleanup."""
        started = asyncio.get_running_loop().create_future()

        async def run():
            run_id = None
            try:
                async with self._account_leases(account_ids):
                    result = prepare()
                    run_id = result["run"]["id"]
                    self._running_tasks[run_id] = asyncio.current_task()
                    started.set_result(result)
                    await execute(run_id)
            except asyncio.CancelledError:
                started.cancel()
                raise
            except Exception as exc:
                if not started.done():
                    started.set_exception(exc)
                else:
                    logger.exception(f"搜索引流执行异常，{self.task_table}")
            finally:
                if run_id is not None:
                    self._running_tasks.pop(run_id, None)

        background = asyncio.create_task(run())
        try:
            return await asyncio.shield(started)
        except asyncio.CancelledError:
            if not started.done():
                background.cancel()
                await asyncio.gather(background, return_exceptions=True)
            raise

    def _ensure_schedule_columns(self, conn):
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({self.task_table})")}
        for name in ("scheduled_at", "schedule_error", "schedule_wait_reason"):
            if name not in columns:
                conn.execute(f"ALTER TABLE {self.task_table} ADD COLUMN {name} TEXT")

    def set_scheduled_start(self, task_id: int, scheduled_at: datetime | None):
        at = None
        if scheduled_at is not None:
            if scheduled_at.utcoffset() is None or scheduled_at <= now_beijing():
                raise ValueError("请选择将来的启动时间，并指定时区")
            at = scheduled_at.astimezone(BEIJING_TZ).isoformat(timespec="microseconds")
        with closing(self._connect()) as conn, conn:
            changed = conn.execute(
                f"UPDATE {self.task_table} SET scheduled_at = ?, schedule_error = NULL, "
                "schedule_wait_reason = NULL, updated_at = ? "
                "WHERE id = ? AND status NOT IN (?, ?, ?)",
                (at, now_beijing_iso(), task_id, *ACTIVE_STATUSES),
            ).rowcount
            if not changed:
                if conn.execute(f"SELECT 1 FROM {self.task_table} WHERE id = ?", (task_id,)).fetchone() is None:
                    raise ValueError("搜索引流任务不存在")
                raise ValueError("任务正在运行，请先停止")
        return self.get_task(task_id)

    def _check_start(self, conn, task_id: int, scheduled_at: str | None, account_ids):
        task = conn.execute(f"SELECT status, scheduled_at FROM {self.task_table} WHERE id = ?", (task_id,)).fetchone()
        if task is None:
            raise ValueError("搜索引流任务不存在")
        if task["scheduled_at"] != scheduled_at:
            raise ValueError("定时计划已变更，请刷新后再操作" if scheduled_at else "该任务已有定时计划，请先取消定时")
        if scheduled_at and scheduled_at > now_beijing().isoformat(timespec="microseconds"):
            raise ValueError("尚未到定时启动时间")
        if task["status"] in ACTIVE_STATUSES:
            raise ValueError("该任务正在运行")

        accounts = set(account_ids)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "douyin_search_outreach_runs" in tables:
            running = conn.execute(
                "SELECT account_id FROM douyin_search_outreach_runs WHERE status IN (?, ?, ?)", ACTIVE_STATUSES,
            ).fetchall()
            if any(row[0] in accounts for row in running):
                raise OutreachAccountBusyError("该账号已有搜索引流任务正在运行")
        if "douyin_link_search_tasks" in tables:
            running = conn.execute(
                "SELECT account_ids_json FROM douyin_link_search_tasks WHERE status IN (?, ?, ?)", ACTIVE_STATUSES,
            ).fetchall()
            if any(accounts.intersection(json.loads(row[0])) for row in running):
                raise OutreachAccountBusyError("选中账号已有链接搜索任务正在运行，请先停止")

    async def dispatch_due_starts(self):
        with closing(self._connect()) as conn:
            due = conn.execute(
                f"SELECT id, scheduled_at, schedule_wait_reason FROM {self.task_table} "
                "WHERE scheduled_at <= ? ORDER BY scheduled_at, id",
                (now_beijing().isoformat(timespec="microseconds"),),
            ).fetchall()
        for task_id, at, previous_wait_reason in due:
            try:
                await self.start_task(task_id, scheduled_at=at)
            except ValueError as exc:
                waiting = isinstance(exc, OutreachAccountBusyError)
                wait_reason = str(exc) if waiting else None
                if waiting and wait_reason == previous_wait_reason:
                    continue
                with closing(self._connect()) as conn, conn:
                    conn.execute(
                        f"UPDATE {self.task_table} SET scheduled_at = ?, schedule_error = ?, "
                        "schedule_wait_reason = ?, updated_at = ? "
                        "WHERE id = ? AND scheduled_at = ?",
                        (at if waiting else None, None if waiting else str(exc), wait_reason,
                         now_beijing_iso(), task_id, at),
                    )
            except Exception:
                logger.exception(f"搜索引流定时启动异常，任务 {self.task_table}/{task_id}")


async def run_outreach_scheduler(*services):
    while True:
        for service in services:
            try:
                await service.dispatch_due_starts()
            except Exception:
                logger.exception(f"读取搜索引流定时计划失败，{service.task_table}")
        await asyncio.sleep(2)
