from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx
import pytest
from fastapi import FastAPI

from app_new.platforms import instagram
from fastapi_app.api.v1.auth import router as auth_router


USER_ID = "1234567890123456789"
COOKIES = [
    {"domain": ".instagram.com", "path": "/", "name": "ds_user_id", "value": USER_ID},
    {"domain": ".instagram.com", "path": "/", "name": "sessionid", "value": "fixture-session"},
]
VIEWER = {"id": USER_ID, "username": "example.user", "profile_pic_url": "https://cdn.example.test/avatar.jpg"}


@pytest.mark.asyncio
async def test_instagram_browser_session_waits_for_verification_then_confirms(monkeypatch):
    from config.conf import LOCAL_CHROME_PATH
    from playwright_worker import worker

    if not LOCAL_CHROME_PATH or not Path(LOCAL_CHROME_PATH).is_file():
        pytest.skip("Local Chromium required for the login page fixture")

    async def create_browser(playwright, **options):
        assert options["headless"] is False
        assert options["launch_kwargs"]["proxy"]["server"] == "http://proxy.example.test:8080"
        assert options["base_context_opts"]["viewport"] == {"width": 1440, "height": 900}
        assert options["base_context_opts"]["ignore_https_errors"] is False
        browser = await playwright.chromium.launch(executable_path=LOCAL_CHROME_PATH, headless=True)
        context = await browser.new_context()

        async def fixture(route):
            if route.request.url.endswith("/api/graphql"):
                await route.fulfill(json={"data": {"xdt_viewer": {"user": VIEWER}}})
                return
            if "/accounts/edit/" in route.request.url:
                html = """<script>
                  fetch('/api/graphql', {method: 'POST', body: new URLSearchParams({
                    fb_api_req_friendly_name: 'PolarisStoriesV3TrayContainerQuery'
                  })})
                </script>"""
            elif "/challenge/" in route.request.url:
                html = '<input autocomplete="one-time-code">'
            elif "/accounts/login/" in route.request.url:
                html = '<input name="password" type="password">'
            else:
                html = '<nav><a href="/direct/inbox/">Inbox</a></nav>'
            await route.fulfill(content_type="text/html", body=html)

        await context.route("**/*", fixture)
        return browser, context, None, {}

    monkeypatch.setattr(instagram, "create_context_with_policy", create_browser)
    monkeypatch.setattr(worker, "sessions", {})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=worker.app), base_url="http://worker") as client:
        start = await client.post(
            "/qrcode/generate",
            params={"platform": "instagram", "account_id": "fixture", "headless": True},
            json={"server": "http://proxy.example.test:8080"},
        )
        assert start.status_code == 200
        details = start.json()["data"]
        assert details["qr_image"] == "" and details["expires_in"] == 600
        session_id = details["session_id"]
        route = f"/qrcode/status/{session_id}"
        adapter = worker.sessions[session_id]["adapter"]
        page = adapter._page
        try:
            status = (await client.get(route)).json()["data"]
            assert status["status"] == "waiting"
            await adapter._context.add_cookies(COOKIES)
            await page.goto(instagram.INSTAGRAM_HOME_URL + "challenge/")
            status = (await client.get(route)).json()["data"]
            assert status["status"] == "waiting" and "安全验证" in status["message"]
            await page.goto(instagram.INSTAGRAM_HOME_URL)
            status = (await client.get(route)).json()["data"]
            assert status["status"] == "confirmed"
            assert status["user_info"]["user_id"] == USER_ID
            assert status["user_info"]["name"] == "@example.user"
            assert status["user_info"]["avatar"] == VIEWER["profile_pic_url"]
            assert page.is_closed() and session_id not in worker.sessions
        finally:
            if session_id in worker.sessions:
                await client.delete(f"/qrcode/cancel/{session_id}")


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_instagram_binding_preserves_uuid_and_does_not_return_cookies(monkeypatch, tmp_path, legacy):
    from myUtils import cookie_manager as cookie_module
    from myUtils import login_status_checker as checker_module
    from playwright_worker import client as worker_client_module

    manager = cookie_module.CookieManager(storage_path=tmp_path / "accounts.sqlite")
    monkeypatch.setattr(cookie_module, "cookie_manager", manager)
    monkeypatch.setattr(checker_module, "cookie_manager", manager)
    monkeypatch.setattr(checker_module, "login_status_checker", checker_module.LoginStatusChecker())
    monkeypatch.setattr(auth_router, "login_sessions", {})
    expected_id = str(uuid5(NAMESPACE_URL, f"urn:instagram:user:{USER_ID}"))
    if legacy:
        expected_id = str(uuid4())
        manager.add_account("instagram", {
            "id": expected_id, "user_id": USER_ID, "name": f"Instagram {USER_ID}",
            "cookie": {"cookies": COOKIES, "origins": []},
        })

    generated_ids = []

    async def generate_qrcode(**kwargs):
        account_id = kwargs["account_id"]
        assert kwargs["platform"] == "instagram" and UUID(account_id).version == 4
        generated_ids.append(account_id)
        return {"session_id": f"session-{len(generated_ids)}", "qr_image": "", "expires_in": 600}

    worker = SimpleNamespace(
        generate_qrcode=generate_qrcode,
        health_info=AsyncMock(return_value={"status": "ok"}),
        poll_status=AsyncMock(return_value={
            "status": "confirmed",
            "user_info": {"user_id": USER_ID, "name": "@example.user"},
            "full_state": {"cookies": COOKIES, "origins": []},
        }),
    )
    monkeypatch.setattr(worker_client_module, "get_worker_client", lambda: worker)

    app = FastAPI()
    app.include_router(auth_router.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app") as client:
        for _ in range(2):
            response = await client.post(
                "/auth/qrcode/generate", params={"platform": "instagram", "account_id": "supplied-placeholder"},
            )
            assert response.status_code == 200
            session_id = response.json()["qr_id"]
            status = await client.get("/auth/qrcode/poll", params={"session_id": session_id})
            assert status.json()["status"] == "confirmed"
            assert set(status.json()["data"]) == {"status", "message", "account_id"}
            assert status.json()["data"]["account_id"] == expected_id

    assert generated_ids[0] != generated_ids[1]
    accounts = manager.list_flat_accounts()
    assert len(accounts) == 1
    assert accounts[0]["account_id"] == expected_id
    assert accounts[0]["name"] == "@example.user"
    assert accounts[0]["user_id"] == USER_ID
    assert accounts[0]["platform_code"] == 7 and accounts[0]["login_status"] == "logged_in"


def test_instagram_identity_requires_a_valid_scoped_session_cookie():
    assert instagram.instagram_session_user_id(COOKIES) == USER_ID
    assert instagram.instagram_session_user_id(COOKIES[:1]) is None
    assert instagram.instagram_session_user_id([COOKIES[0], {**COOKIES[1], "expires": 1}]) is None
    assert instagram.instagram_session_user_id([COOKIES[0], {**COOKIES[1], "domain": "instagram.com.example"}]) is None


def test_instagram_viewer_rejects_a_different_platform_user():
    payload = {"data": {"xdt_viewer": {"user": VIEWER}}}
    assert instagram._instagram_viewer_identity(payload, "987654321") is None
