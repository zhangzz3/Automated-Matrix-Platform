from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from fastapi_app.api.v1.auth import router as auth_router
from fastapi_app.models.ip_pool import IPStatus


class _FakeIPPoolService:
    def __init__(self, ip, healthy=True):
        self.ip = ip
        self.healthy = healthy
        self.status_updates = []
        self.bound = []
        self.usage = []

    def get_ip(self, ip_id):
        return self.ip if ip_id == self.ip.id else None

    async def check_ip_health(self, ip):
        assert ip is self.ip
        return self.healthy

    def update_ip_status(self, ip_id, status):
        self.status_updates.append((ip_id, status))

    def get_playwright_proxy_config(self, ip):
        assert ip is self.ip
        return {"server": f"socks5://{ip.ip}:{ip.port}", "username": "user", "password": "pass"}

    def bind_account_to_ip(self, ip_id, account_id):
        self.bound.append((ip_id, account_id))
        if self.ip and ip_id == self.ip.id:
            self.ip.bound_account_ids = list(getattr(self.ip, "bound_account_ids", []))
            if account_id not in self.ip.bound_account_ids:
                self.ip.bound_account_ids.append(account_id)
        return True

    def record_usage(self, ip_id, success):
        self.usage.append((ip_id, success))


class _FakeCookieManager:
    def __init__(self, accounts):
        self.accounts = accounts

    def list_flat_accounts(self):
        return [dict(account) for account in self.accounts]

    def get_account_by_id(self, account_id):
        return next((dict(account) for account in self.accounts if account["account_id"] == account_id), None)


@pytest.mark.asyncio
async def test_prepare_login_proxy_checks_health_before_worker_uses_it(monkeypatch):
    ip = SimpleNamespace(
        id="ip-login-1",
        ip="proxy.example.test",
        port=1080,
        protocol="socks5",
        status="available",
        bound_account_ids=[],
        max_bindings=2,
    )
    service = _FakeIPPoolService(ip, healthy=True)
    monkeypatch.setattr("fastapi_app.services.ip_pool_service.get_ip_pool_service", lambda: service)

    result = await auth_router._prepare_login_proxy(ip.id)

    assert result["id"] == ip.id
    assert result["proxy"]["server"] == "socks5://proxy.example.test:1080"
    assert service.status_updates == [(ip.id, IPStatus.AVAILABLE)]


@pytest.mark.asyncio
async def test_prepare_login_proxy_allows_explicit_local_direct_for_testing():
    result = await auth_router._prepare_login_proxy(auth_router.LOCAL_DIRECT_LOGIN_PROXY)

    assert result is None


@pytest.mark.asyncio
async def test_prepare_login_proxy_allows_missing_proxy_for_backwards_compatibility():
    result = await auth_router._prepare_login_proxy(None)

    assert result is None


@pytest.mark.asyncio
async def test_prepare_login_proxy_refuses_unhealthy_proxy(monkeypatch):
    ip = SimpleNamespace(
        id="ip-login-2",
        ip="proxy.example.test",
        port=1080,
        protocol="socks5",
        status="available",
        bound_account_ids=[],
        max_bindings=2,
    )
    service = _FakeIPPoolService(ip, healthy=False)
    monkeypatch.setattr("fastapi_app.services.ip_pool_service.get_ip_pool_service", lambda: service)

    with pytest.raises(ValueError, match="检测失败"):
        await auth_router._prepare_login_proxy(ip.id)

    assert service.status_updates == [(ip.id, IPStatus.FAILED)]


def test_login_proxy_is_bound_only_after_a_saved_account_is_resolved(monkeypatch):
    ip = SimpleNamespace(id="ip-login-3", bound_account_ids=[])
    service = _FakeIPPoolService(ip)
    accounts = [{"account_id": "persisted-account", "platform": "tiktok", "user_id": "platform-user"}]
    monkeypatch.setattr("fastapi_app.services.ip_pool_service.get_ip_pool_service", lambda: service)
    monkeypatch.setattr("myUtils.cookie_manager.cookie_manager", _FakeCookieManager(accounts), raising=False)

    binding = auth_router._bind_login_proxy_after_success(
        {"login_ip_id": ip.id, "account_id": "temporary-account", "platform": "tiktok"},
        {"user_id": "platform-user"},
    )

    assert binding == {"ip_id": ip.id, "account_id": "persisted-account"}
    assert service.bound == [(ip.id, "persisted-account")]
    assert service.usage == [(ip.id, True)]


@pytest.mark.parametrize("bind_result, message", [(False, "未接受账号绑定"), (True, "绑定结果校验失败")])
def test_login_proxy_binding_rejects_false_or_unverified_service_result(monkeypatch, bind_result, message):
    ip = SimpleNamespace(id="ip-login-4", bound_account_ids=[])
    service = _FakeIPPoolService(ip)
    service.bind_account_to_ip = lambda *_: bind_result
    monkeypatch.setattr("fastapi_app.services.ip_pool_service.get_ip_pool_service", lambda: service)
    monkeypatch.setattr(
        "myUtils.cookie_manager.cookie_manager",
        _FakeCookieManager([{"account_id": "persisted-account", "platform": "tiktok", "user_id": "platform-user"}]),
        raising=False,
    )

    with pytest.raises(ValueError, match=message):
        auth_router._bind_login_proxy_after_success(
            {"login_ip_id": ip.id, "account_id": "temporary-account", "platform": "tiktok"},
            {"user_id": "platform-user"},
        )
    assert service.usage == []


def test_login_proxy_binding_is_saved_and_visible_to_pool_statistics(monkeypatch, tmp_path):
    import json
    from fastapi_app.models.ip_pool import ProxyIP
    from fastapi_app.services.ip_pool_service import IPPoolService

    service = IPPoolService.__new__(IPPoolService)
    service.ip_pool_file = tmp_path / "ip_pool.json"
    ip = ProxyIP(ip="proxy.example.test", port=1080, protocol="socks5")
    service.ips = {ip.id: ip}
    monkeypatch.setattr("fastapi_app.services.ip_pool_service.get_ip_pool_service", lambda: service)
    monkeypatch.setattr("myUtils.cookie_manager.cookie_manager", _FakeCookieManager([
        {"account_id": "saved-account", "platform": "douyin", "user_id": "test-user"},
    ]), raising=False)

    result = auth_router._bind_login_proxy_after_success(
        {"login_ip_id": ip.id, "account_id": "temporary-account", "platform": "douyin"},
        {"user_id": "test-user"},
    )

    assert result == {"ip_id": ip.id, "account_id": "saved-account"}
    assert json.loads(service.ip_pool_file.read_text(encoding="utf-8"))[0]["bound_account_ids"] == ["saved-account"]
    service.ips = {}
    service._load_ips()
    assert service.get_statistics().total_bindings == 1
    assert service.get_ip_for_account("saved-account").id == ip.id
