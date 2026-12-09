"""No real accounts, cookies, browsers, or IP-pool writes are used here."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from fastapi_app.api.v1.auth import router as auth
from fastapi_app.api.v1.auth.schemas import PlatformType


@pytest.fixture
def login(monkeypatch):
    session = {
        "platform": PlatformType.DOUYIN, "account_id": "test-local-account",
        "worker_session_id": "test-session", "status": "waiting", "created_at": auth.time.time(),
    }
    monkeypatch.setattr(auth, "login_sessions", {"test-session": session})
    worker = SimpleNamespace(
        poll_status=AsyncMock(return_value={
            "status": "confirmed", "message": "Login successful",
            "user_info": {"user_id": "test-platform-user", "name": "Test User", "avatar": "test-avatar"},
            "cookies": {}, "full_state": None,
        }),
        cancel_session=AsyncMock(),
    )
    monkeypatch.setattr("playwright_worker.client.get_worker_client", lambda: worker)
    monkeypatch.setattr(auth, "_bind_login_proxy_after_success", lambda *_: None)
    return session, worker


@pytest.mark.asyncio
async def test_saving_is_visible_and_concurrent_polls_do_not_duplicate_writes(login, monkeypatch):
    session, worker = login
    release = asyncio.Event()

    async def delayed_save(*_):
        await release.wait()

    save = AsyncMock(side_effect=delayed_save)
    monkeypatch.setattr(auth, "_save_douyin_login", save)
    results = await asyncio.gather(*(auth.poll_login_status("test-session") for _ in range(3)))
    assert all(item.status == "saving" and item.data is None for item in results)
    assert "保存" in results[0].message
    worker.poll_status.assert_awaited_once()
    save.assert_awaited_once()
    release.set()
    await session["poll_task"]
    for _ in range(2):
        result = await auth.poll_login_status("test-session")
        assert result.status == "confirmed" and result.success
    worker.poll_status.assert_awaited_once()
    save.assert_awaited_once()


@pytest.mark.asyncio
async def test_scanned_never_means_saving(login):
    _, worker = login
    worker.poll_status.return_value = {"status": "scanned", "message": "Confirm on phone"}
    result = await auth.poll_login_status("test-session")
    assert result.status == "scanned"
    assert "response" not in auth.login_sessions["test-session"]


@pytest.mark.asyncio
async def test_slow_worker_does_not_invent_login_confirmation(login):
    session, worker = login
    release = asyncio.Event()

    async def delayed_poll(*_):
        await release.wait()
        return {"status": "waiting"}

    worker.poll_status.side_effect = delayed_poll
    result = await auth.poll_login_status("test-session")
    assert result.status == "waiting"
    release.set()
    await session["poll_task"]


@pytest.mark.asyncio
async def test_save_failure_is_cached_not_reported_as_success(login, monkeypatch):
    monkeypatch.setattr(auth, "_save_douyin_login", AsyncMock(side_effect=ValueError("test save failed")))
    result = await auth.poll_login_status("test-session")
    assert result.status == "failed" and not result.success
    assert "test save failed" in result.message
    assert (await auth.poll_login_status("test-session")).status == "failed"


@pytest.mark.asyncio
async def test_binding_failure_keeps_saved_login_success(login, monkeypatch):
    monkeypatch.setattr(auth, "_save_douyin_login", AsyncMock())

    def binding_failure(*_):
        raise ValueError("test binding failed")

    monkeypatch.setattr(auth, "_bind_login_proxy_after_success", binding_failure)
    result = await auth.poll_login_status("test-session")
    assert result.status == "confirmed" and result.success
    assert result.data["proxy_binding"]["bound"] is False


@pytest.mark.asyncio
async def test_closing_dialog_during_save_does_not_cancel_write(login, monkeypatch):
    session, worker = login
    release = asyncio.Event()

    async def delayed_save(*_):
        await release.wait()

    monkeypatch.setattr(auth, "_save_douyin_login", AsyncMock(side_effect=delayed_save))
    assert (await auth.poll_login_status("test-session")).status == "saving"
    assert (await auth.delete_session("test-session"))["success"]
    assert not session["poll_task"].cancelled()
    worker.cancel_session.assert_not_awaited()
    release.set()
    await session["poll_task"]
    assert (await auth.poll_login_status("test-session")).status == "confirmed"


@pytest.mark.asyncio
async def test_save_timeout_exits_saving_state(login, monkeypatch):
    session, _ = login
    monkeypatch.setattr(auth, "LOGIN_POLL_TIMEOUT_SECONDS", 0.02)

    async def never_save(*_):
        await asyncio.Event().wait()

    monkeypatch.setattr(auth, "_save_douyin_login", never_save)
    result = await auth.poll_login_status("test-session")
    assert result.status == "failed" and "超时" in result.message
    assert "poll_task" not in session
    assert session["response"].status == "failed"


@pytest.mark.asyncio
async def test_transport_failure_is_retriable(login):
    _, worker = login
    worker.poll_status.side_effect = RuntimeError("test worker unavailable")
    with pytest.raises(HTTPException):
        await auth.poll_login_status("test-session")
    worker.poll_status.side_effect = None
    worker.poll_status.return_value = {"status": "waiting"}
    assert (await auth.poll_login_status("test-session")).status == "waiting"


def test_terminal_result_expiry(login):
    session, _ = login
    session["finished_at"] = auth.time.time() - auth.LOGIN_RESULT_TTL_SECONDS - 1
    auth._prune_completed_login_sessions()
    assert "test-session" not in auth.login_sessions


@pytest.mark.asyncio
async def test_disconnected_http_caller_does_not_cancel_save(login, monkeypatch):
    session, _ = login
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed_save(*_):
        started.set()
        await release.wait()

    monkeypatch.setattr(auth, "_save_douyin_login", delayed_save)
    caller = asyncio.create_task(auth.poll_login_status("test-session"))
    await started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert not session["poll_task"].cancelled()
    release.set()
    await session["poll_task"]
    assert (await auth.poll_login_status("test-session")).status == "confirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,save_name", [
    (PlatformType.BILIBILI, "_save_bilibili_login"),
    (PlatformType.XIAOHONGSHU, "_save_xiaohongshu_login"),
    (PlatformType.KUAISHOU, "_save_kuaishou_login"),
    (PlatformType.TENCENT, "_save_tencent_login"),
    (PlatformType.TIKTOK, "_save_tiktok_login"),
])
async def test_other_platform_save_dispatch_preserved(login, monkeypatch, platform, save_name):
    session, _ = login
    session["platform"] = platform
    save = AsyncMock()
    monkeypatch.setattr(auth, save_name, save)
    response = await auth.poll_login_status("test-session")
    assert response.status == "confirmed"
    save.assert_awaited_once()


@pytest.mark.asyncio
async def test_http_schema_exposes_saving_then_final_result(login, monkeypatch):
    import httpx
    from fastapi import FastAPI

    session, _ = login
    release = asyncio.Event()

    async def delayed_save(*_):
        await release.wait()

    monkeypatch.setattr(auth, "_save_douyin_login", delayed_save)
    app = FastAPI()
    app.include_router(auth.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/auth/qrcode/poll", params={"session_id": "test-session"})
        assert response.status_code == 200
        assert response.json()["status"] == "saving"
        assert response.json()["data"] is None
        assert "poll_task" not in response.text
        release.set()
        await session["poll_task"]
        response = await client.get("/auth/qrcode/poll", params={"session_id": "test-session"})
        assert response.status_code == 200
        assert response.json()["status"] == "confirmed"
