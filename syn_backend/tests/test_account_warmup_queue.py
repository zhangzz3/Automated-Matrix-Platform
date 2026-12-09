import asyncio
import importlib
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


warmup = importlib.import_module("fastapi_app.api.v1.account_warmup.router")


class AccountWarmupQueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        warmup._WARMUP_QUEUE.clear()
        warmup._WARMUP_QUEUED_IDS.clear()
        warmup._WARMUP_ACTIVE_IDS.clear()
        warmup._RUNNING_RECORDS.clear()
        warmup._WARMUP_QUEUE_SEQUENCE = 0
        warmup._WARMUP_DISPATCHER_TASK = None
        warmup._WARMUP_QUEUE_EVENT = None
        warmup._WARMUP_QUEUE_LOOP = None

    def tearDown(self):
        task = warmup._WARMUP_DISPATCHER_TASK
        if task and not task.done():
            task.cancel()

    def test_default_limit_is_five_and_environment_override_is_local_to_warmup(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(warmup, "_load_store", return_value={"settings": {}}):
                self.assertEqual(warmup._get_warmup_max_concurrency(), 5)
        with patch.dict(os.environ, {"ACCOUNT_WARMUP_MAX_CONCURRENCY": "3"}, clear=False):
            with patch.object(warmup, "_load_store", return_value={"settings": {}}):
                self.assertEqual(warmup._get_warmup_max_concurrency(), 3)

    def test_persisted_concurrency_overrides_environment_and_is_bounded(self):
        with patch.dict(os.environ, {"ACCOUNT_WARMUP_MAX_CONCURRENCY": "3"}, clear=False):
            with patch.object(warmup, "_load_store", return_value={"settings": {"max_concurrency": 8}}):
                self.assertEqual(warmup._get_warmup_max_concurrency(), 8)
            with patch.object(warmup, "_load_store", return_value={"settings": {"max_concurrency": 99}}):
                self.assertEqual(warmup._get_warmup_max_concurrency(), 20)

    async def test_queue_config_is_persisted_and_notifies_dispatcher(self):
        store = {"settings": {}}
        with (
            patch.object(warmup, "_load_store", return_value=store),
            patch.object(warmup, "_save_store") as save_store,
            patch.object(warmup, "_ensure_warmup_dispatcher") as ensure_dispatcher,
            patch.object(warmup, "_notify_warmup_dispatcher") as notify_dispatcher,
        ):
            response = await warmup.update_queue_config(warmup.WarmupQueueConfigPayload(max_concurrency=7))
        self.assertEqual(store["settings"]["max_concurrency"], 7)
        self.assertEqual(response["data"]["warmup_concurrency"], 7)
        save_store.assert_called_once_with(store)
        ensure_dispatcher.assert_called_once_with()
        notify_dispatcher.assert_called_once_with()

    async def test_dispatcher_starts_only_five_and_preserves_fifo_order(self):
        records = [{"id": f"r{i}", "status": "queued", "created_at": str(i)} for i in range(10)]
        store = {"records": records}
        started = []
        release = {record["id"]: asyncio.Event() for record in records}

        async def execute(record_id):
            started.append(record_id)
            await release[record_id].wait()
            record = next(item for item in records if item["id"] == record_id)
            record["status"] = "finished"

        with (
            patch.object(warmup, "_load_store", return_value=store),
            patch.object(warmup, "_save_store"),
            patch.object(warmup, "_execute_warmup_record", new=execute),
        ):
            for record in records:
                warmup._schedule_warmup_record(record["id"])
            await asyncio.sleep(0.05)
            self.assertEqual(started, ["r0", "r1", "r2", "r3", "r4"])
            self.assertEqual(list(warmup._WARMUP_QUEUE), ["r5", "r6", "r7", "r8", "r9"])

            release["r0"].set()
            await asyncio.sleep(0.05)
            self.assertEqual(started[:6], ["r0", "r1", "r2", "r3", "r4", "r5"])
            self.assertLessEqual(len(warmup._WARMUP_ACTIVE_IDS), 5)

            for event in release.values():
                event.set()
            await asyncio.sleep(0.05)

    async def test_first_failure_requeues_and_second_failure_is_final(self):
        record = {"id": "r1", "status": "queued", "failure_count": 0, "attempt_count": 0}
        store = {"records": [record]}
        calls = 0

        async def execute(_record_id):
            nonlocal calls
            calls += 1
            record["status"] = "failed"

        with (
            patch.object(warmup, "_load_store", return_value=store),
            patch.object(warmup, "_save_store"),
            patch.object(warmup, "_execute_warmup_record", new=execute),
        ):
            await warmup._run_warmup_queue_item("r1")
            self.assertEqual(record["failure_count"], 1)
            self.assertEqual(record["status"], "queued")
            self.assertIn("r1", warmup._WARMUP_QUEUED_IDS)

            warmup._WARMUP_QUEUE.clear()
            warmup._WARMUP_QUEUED_IDS.clear()
            record["status"] = "queued"
            await warmup._run_warmup_queue_item("r1")
            self.assertEqual(calls, 2)
            self.assertEqual(record["failure_count"], 2)
            self.assertEqual(record["status"], "failed")
            self.assertNotIn("r1", warmup._WARMUP_QUEUED_IDS)

    async def test_cancelled_queued_record_is_not_started(self):
        records = [{"id": "r1", "status": "queued"}, {"id": "r2", "status": "queued"}]
        store = {"records": records}
        started = []

        async def execute(record_id):
            started.append(record_id)
            next(item for item in records if item["id"] == record_id)["status"] = "finished"

        with (
            patch.object(warmup, "_load_store", return_value=store),
            patch.object(warmup, "_save_store"),
            patch.object(warmup, "_execute_warmup_record", new=execute),
        ):
            warmup._schedule_warmup_record("r1")
            warmup._schedule_warmup_record("r2")
            records[0]["status"] = "cancelled"
            warmup._WARMUP_QUEUED_IDS.discard("r1")
            await asyncio.sleep(0.08)
            self.assertNotIn("r1", started)

    async def test_cancel_all_stops_running_and_queued_records_only(self):
        records = [
            {"id": "running", "status": "running", "summary": "执行中"},
            {"id": "queued", "status": "queued", "summary": "排队中"},
            {"id": "finished", "status": "finished", "summary": "已完成"},
        ]
        store = {"records": records}
        running_task = MagicMock()
        running_task.done.return_value = False
        stale_active_finished_task = MagicMock()
        stale_active_finished_task.done.return_value = False
        warmup._WARMUP_ACTIVE_IDS.add("running")
        warmup._WARMUP_ACTIVE_IDS.add("finished")
        warmup._WARMUP_QUEUE.append("queued")
        warmup._WARMUP_QUEUED_IDS.add("queued")
        warmup._RUNNING_RECORDS["running"] = running_task
        warmup._RUNNING_RECORDS["finished"] = stale_active_finished_task

        with (
            patch.object(warmup, "_load_store", return_value=store),
            patch.object(warmup, "_save_store"),
            patch.object(warmup, "_refresh_warmup_queue_metadata"),
            patch.object(warmup, "_notify_warmup_dispatcher"),
        ):
            result = await warmup.cancel_all_records()

        self.assertEqual(result["data"]["cancelled_count"], 2)
        self.assertEqual(result["data"]["running_cancelled"], 1)
        self.assertEqual(result["data"]["queued_cancelled"], 1)
        self.assertEqual(records[0]["status"], "cancelled")
        self.assertEqual(records[1]["status"], "cancelled")
        self.assertEqual(records[2]["status"], "finished")
        self.assertEqual(records[0]["summary"], "用户已停止全部养号操作")
        self.assertEqual(records[1]["summary"], "用户已停止全部养号操作")
        running_task.cancel.assert_called_once_with()
        stale_active_finished_task.cancel.assert_not_called()
        self.assertFalse(warmup._WARMUP_QUEUE)
        self.assertFalse(warmup._WARMUP_QUEUED_IDS)


if __name__ == "__main__":
    unittest.main()
