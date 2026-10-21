"""Comment-sync deletion gates and failure reporting; no real platform requests."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from fastapi_app.api.v1.comment_replies import router as api
from fastapi_app.services.comment_reply_service import CommentReplyService


@pytest.fixture
def service(tmp_path):
    return CommentReplyService(tmp_path / "comments.db")


def comment(service, level=1):
    return service._normalize_douyin_comment(
        {"account_id": "test-account", "name": "Test author"},
        {"video_id": "test-video", "title": "Test video"},
        {"cid": f"test-comment-{level}", "text": "test keyword", "user": {"uid": "test-visitor"}},
        parent_comment_id="test-parent" if level == 2 else "",
        comment_level=level,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [1, 2])
@pytest.mark.parametrize("rule_allows", [False, True])
@pytest.mark.parametrize("operation_allows", [False, True])
async def test_deletion_requires_rule_and_operation_opt_in(service, monkeypatch, level, rule_allows, operation_allows):
    rule = service.create_delete_rule(
        platform="douyin", name="Test rule", keywords=["keyword"], auto_delete=rule_allows,
    )
    delete = AsyncMock(return_value={"deleted": True, "comment": {"id": 1, "status": "deleted"}})
    monkeypatch.setattr(service, "delete_comment", delete)
    saved, replied, deleted = await service._save_synced_douyin_comment(
        comment(service, level), auto_reply=False, ai_reply=False, auto_delete=operation_allows,
    )
    assert delete.await_count == int(rule_allows and operation_allows)
    assert deleted == int(rule_allows and operation_allows)
    assert replied == 0
    if not deleted:
        assert saved["matched_delete_rule_id"] == rule["id"]
        assert saved["status"] == "delete_pending"


@pytest.mark.asyncio
async def test_legacy_sync_calls_never_delete_even_when_auto_reply_is_on(service, monkeypatch):
    service.create_delete_rule(platform="douyin", name="Test rule", keywords=["keyword"], auto_delete=True)
    delete = AsyncMock()
    monkeypatch.setattr(service, "delete_comment", delete)
    await service._save_synced_douyin_comment(comment(service), auto_reply=True)
    delete.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_delete", [False, True])
async def test_single_account_pipeline_passes_gate_to_both_comment_levels(service, monkeypatch, allow_delete):
    monkeypatch.setattr(service, "_find_account", lambda *_: {"account_id": "test-account"})
    monkeypatch.setattr(service, "_cookie_header_for_account", lambda *_: "test-only-cookie")
    monkeypatch.setattr(service, "_target_videos", lambda **_: [{"video_id": "test-video"}])
    crawler = SimpleNamespace(fetch_video_comments=AsyncMock(return_value={"comments": [{
        "cid": "test-root", "text": "test keyword", "user": {"uid": "test-visitor"},
    }]}))
    monkeypatch.setattr(service, "_build_douyin_crawler", AsyncMock(return_value=crawler))
    monkeypatch.setattr(service, "_fetch_douyin_comment_replies", AsyncMock(return_value=[{
        "cid": "test-child", "text": "test keyword", "user": {"uid": "test-visitor"},
    }]))
    save = AsyncMock(side_effect=lambda normalized, **_: (normalized, 0, 0))
    monkeypatch.setattr(service, "_save_synced_douyin_comment", save)
    result = await service.sync_douyin_comments(account_id="test-account", auto_delete=allow_delete)
    assert result["synced_count"] == 2
    assert save.await_count == 2
    assert all(call.kwargs["auto_delete"] is allow_delete for call in save.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("ok_count,status", [(0, "failed"), (1, "partial"), (2, "success")])
async def test_all_account_sync_reports_failures_and_passes_gate(service, monkeypatch, ok_count, status):
    monkeypatch.setattr(service, "_list_platform_accounts", lambda *_: [
        {"account_id": "test-0"}, {"account_id": "test-1"},
    ])

    async def sync_one(*, account_id, **_):
        if int(account_id[-1]) >= ok_count:
            raise ValueError("test account unavailable")
        return {"items": [{"id": account_id}], "synced_count": 1, "level1_count": 1}

    sync = AsyncMock(side_effect=sync_one)
    monkeypatch.setattr(service, "_sync_single_douyin_account", sync)
    result = await service.sync_douyin_comments(account_id="all", auto_delete=True)
    assert result["sync_status"] == status
    assert result["success_count"] == ok_count
    assert result["failed_count"] == 2 - ok_count
    assert len(result["errors"]) == 2 - ok_count
    assert result["synced_count"] == ok_count
    assert bool(result["error_summary"]) is (ok_count != 2)
    assert all(call.kwargs["auto_delete"] is True for call in sync.await_args_list)


@pytest.mark.parametrize("config,expected", [({}, False), ({"auto_delete": True}, True), ({"auto_delete": "false"}, False)])
def test_persisted_worker_config_requires_explicit_opt_in(service, config, expected):
    service._persist_auto_config({"account_id": "test-account", **config}, enabled=True)
    restored = CommentReplyService(service.db_path)
    assert restored._auto_config["auto_delete"] is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_delete", [False, True])
async def test_worker_persists_gate_and_keeps_sync_error_visible(service, monkeypatch, allow_delete):
    monkeypatch.setattr(service, "_find_account", lambda *_: {"account_id": "test-account"})
    called = asyncio.Event()

    async def sync(**_):
        called.set()
        return {"sync_status": "failed", "error_summary": "test sync failure"}

    sync_mock = AsyncMock(side_effect=sync)
    monkeypatch.setattr(service, "sync_douyin_comments", sync_mock)
    try:
        await service.start_auto_reply_worker(account_id="test-account", auto_delete=allow_delete)
        await asyncio.wait_for(called.wait(), timeout=2)
        sync_mock.assert_awaited_once()
        assert sync_mock.await_args.kwargs["auto_delete"] is allow_delete
        assert service._auto_last_error == "test sync failure"
        assert CommentReplyService(service.db_path)._auto_config["auto_delete"] is allow_delete
    finally:
        await service.stop_auto_reply_worker()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["success", "partial", "failed"])
async def test_sync_api_reports_truthful_success_and_defaults_deletion_off(monkeypatch, status):
    result = {"sync_status": status, "synced_count": 0, "error_summary": None if status == "success" else "test sync failure"}
    sync = AsyncMock(return_value=result)
    monkeypatch.setattr(api, "comment_reply_service", SimpleNamespace(sync_douyin_comments=sync))
    app = FastAPI()
    app.include_router(api.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/comment-replies/douyin/sync", json={})
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is (status != "failed")
    assert body["data"]["sync_status"] == status
    assert sync.await_args.kwargs["auto_delete"] is False
    if status != "success":
        assert body["message"] == "test sync failure"


@pytest.mark.asyncio
@pytest.mark.parametrize("path,method", [("douyin/sync", "sync_douyin_comments"), ("auto/start", "start_auto_reply_worker")])
@pytest.mark.parametrize("allow_delete", [False, True])
async def test_api_passes_explicit_gate(monkeypatch, path, method, allow_delete):
    handler = AsyncMock(return_value={})
    monkeypatch.setattr(api, "comment_reply_service", SimpleNamespace(**{method: handler}))
    app = FastAPI()
    app.include_router(api.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/comment-replies/{path}", json={"auto_delete": allow_delete})
    assert response.status_code == 200
    assert handler.await_args.kwargs["auto_delete"] is allow_delete


def test_old_worker_request_defaults_deletion_off():
    assert api.AutoReplyWorkerRequest().auto_delete is False


def test_status_advertises_safe_sync_contract(service):
    assert service.get_auto_reply_status()["supports_auto_delete_gate"] is True
