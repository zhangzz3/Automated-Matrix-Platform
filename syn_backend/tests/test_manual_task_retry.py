"""人工重试契约回归：只使用临时 SQLite 和模拟 Celery/Redis，不触发发布。"""
import importlib
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fastapi_app.services import manual_task_manager as manager_module
from fastapi_app.services.manual_task_manager import ManualTaskManager, ManualTaskRetryError


@pytest.fixture
def retry_env(monkeypatch, tmp_path):
    monkeypatch.setattr(manager_module, "DB_PATH", tmp_path / "task_queue.db")
    manager = ManualTaskManager()
    task_data = {
        "platform": 3, "account_id": "test-account", "file_id": "test-material",
        "title": "test-title", "description": "test-description", "tags": ["test-tag"],
        "content_type": "image", "image_paths": ["test-image.jpg"],
        "music": {"music_id": "test-music", "source": "recommend", "category_id": "test-category"},
        "cookie_file": "test-cookie.json", "schedule_time": None,
    }
    manager.add_task(
        task_id="original", task_type="publish_failed", platform="3",
        account_id="test-account", reason="test-failure", metadata=task_data,
    )
    states = {"original": {"status": "failed", "priority": 7}}
    calls = []
    events = []

    def create_task(**kwargs):
        events.append("create")
        states[kwargs["task_id"]] = {**kwargs, "status": "pending"}
        return True

    def apply_async(**kwargs):
        events.append("enqueue")
        assert states[kwargs["task_id"]]["status"] == "pending"
        calls.append(kwargs)
        # 模拟任务立即开始；提交完不能再把 running 覆盖为 pending。
        states[kwargs["task_id"]]["status"] = "running"
        return SimpleNamespace(id=kwargs["task_id"])

    state_manager = SimpleNamespace(
        get_task_state=lambda task_id: states.get(task_id),
        create_task=create_task,
        delete_task=lambda task_id: states.pop(task_id, None),
    )
    publisher = SimpleNamespace(apply_async=apply_async)
    monkeypatch.setitem(sys.modules, "fastapi_app.tasks.publish_tasks",
                        SimpleNamespace(publish_single_task=publisher))
    monkeypatch.setitem(sys.modules, "fastapi_app.tasks.task_state_manager",
                        SimpleNamespace(task_state_manager=state_manager))
    return SimpleNamespace(manager=manager, data=task_data, states=states, calls=calls,
                           events=events, publisher=publisher, state_manager=state_manager)


def test_retry_enqueues_full_payload_and_removes_pending_manual_record(retry_env):
    env = retry_env
    result = env.manager.retry_task("original")
    new_id = result["new_task_id"]
    assert new_id != "original"
    assert result["already_queued"] is False
    assert env.events == ["create", "enqueue"]
    assert env.calls == [{"kwargs": {"task_data": env.data}, "task_id": new_id,
                          "priority": 7, "retry": False}]
    assert env.states[new_id]["status"] == "running"
    assert env.states["original"]["status"] == "failed"
    record = env.manager.get_task("original")
    assert record["status"] == "completed"
    assert record["retry_count"] == 1
    assert record["metadata"]["_manual_retry_task_id"] == new_id
    assert env.manager.get_pending_tasks() == []
    assert env.manager.get_stats()["pending"] == 0


def test_duplicate_retry_returns_same_id_without_second_publish(retry_env):
    first = retry_env.manager.retry_task("original")
    second = retry_env.manager.retry_task("original")
    assert second["already_queued"] is True
    assert second["new_task_id"] == first["new_task_id"]
    assert len(retry_env.calls) == 1
    assert retry_env.manager.get_task("original")["retry_count"] == 1


def test_concurrent_clicks_submit_only_once(retry_env):
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: retry_env.manager.retry_task("original"), range(2)))
    assert len({result["new_task_id"] for result in results}) == 1
    assert len(retry_env.calls) == 1


def test_broker_failure_preserves_manual_task_and_retry_count(retry_env):
    def fail(**kwargs):
        raise ConnectionError("test broker unavailable")

    retry_env.publisher.apply_async = fail
    with pytest.raises(ManualTaskRetryError) as caught:
        retry_env.manager.retry_task("original")
    assert caught.value.status_code == 503
    record = retry_env.manager.get_task("original")
    assert record["status"] == "pending"
    assert record["retry_count"] == 0
    assert record["metadata"] == retry_env.data
    assert list(retry_env.states) == ["original"]


def test_state_storage_failure_does_not_enqueue(retry_env):
    retry_env.state_manager.create_task = lambda **_: False
    with pytest.raises(ManualTaskRetryError) as caught:
        retry_env.manager.retry_task("original")
    assert caught.value.status_code == 503
    assert retry_env.calls == []
    assert retry_env.manager.get_task("original")["retry_count"] == 0


@pytest.mark.parametrize("status", ["running", "pending", "success", "retry", "cancelled"])
def test_rejects_original_task_that_is_not_failed(retry_env, status):
    retry_env.states["original"]["status"] = status
    with pytest.raises(ManualTaskRetryError) as caught:
        retry_env.manager.retry_task("original")
    assert caught.value.status_code == 409
    assert retry_env.calls == []


def test_expired_original_redis_state_uses_saved_manual_payload(retry_env):
    retry_env.states.clear()
    retry_env.manager.retry_task("original")
    assert retry_env.calls[0]["kwargs"]["task_data"] == retry_env.data


@pytest.mark.parametrize("metadata", [None, "bad json", "[]", "{}", '{"platform":3}'])
def test_rejects_incomplete_or_corrupt_saved_payload(retry_env, metadata):
    with sqlite3.connect(retry_env.manager.db_path) as conn:
        conn.execute("UPDATE manual_tasks SET metadata = ?", (metadata,))
    with pytest.raises(ManualTaskRetryError):
        retry_env.manager.retry_task("original")
    assert retry_env.calls == []


def test_limit_does_not_hide_manual_task_or_enqueue(retry_env):
    with sqlite3.connect(retry_env.manager.db_path) as conn:
        conn.execute("UPDATE manual_tasks SET retry_count = max_retries")
    with pytest.raises(ManualTaskRetryError, match="最大重试次数"):
        retry_env.manager.retry_task("original")
    assert len(retry_env.manager.get_pending_tasks()) == 1
    assert retry_env.calls == []


@pytest.fixture
def client(retry_env, monkeypatch):
    router_module = importlib.import_module("fastapi_app.api.v1.manual_tasks.router")
    monkeypatch.setattr(router_module, "manual_task_manager", retry_env.manager)
    app = FastAPI()
    app.include_router(router_module.router, prefix="/api/v1")
    with TestClient(app) as test_client:
        yield test_client


def test_api_success_requires_actual_queue_submission(client, retry_env):
    response = client.post("/api/v1/manual-tasks/original/retry")
    assert response.status_code == 200
    result = response.json()
    assert result["success"] is True
    assert result["new_task_id"] == retry_env.calls[0]["task_id"]
    assert client.get("/api/v1/manual-tasks/list").json()["data"]["total"] == 0
    assert client.post("/api/v1/manual-tasks/original/retry").json()["already_queued"] is True
    assert len(retry_env.calls) == 1


def test_api_missing_task_is_404(client):
    assert client.post("/api/v1/manual-tasks/missing/retry").status_code == 404


def test_api_queue_failure_is_not_success(client, retry_env):
    retry_env.state_manager.create_task = lambda **_: False
    response = client.post("/api/v1/manual-tasks/original/retry")
    assert response.status_code == 503
    assert "不可用" in response.json()["detail"]
    assert retry_env.calls == []
