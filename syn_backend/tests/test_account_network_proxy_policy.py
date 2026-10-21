from types import SimpleNamespace

import myUtils.account_network as account_network


class _FakeCookieManager:
    def __init__(self, accounts):
        self._accounts = accounts

    def get_account_by_id(self, account_id):
        for account in self._accounts:
            if account.get("account_id") == account_id:
                return dict(account)
        return None

    def list_flat_accounts(self):
        return [dict(account) for account in self._accounts]


class _FakeIpPoolService:
    def __init__(self, ip):
        self._ip = ip

    def get_ip_for_account(self, account_id):
        return self._ip

    def get_playwright_proxy_config(self, ip):
        return {
            "server": f"{ip.protocol}://{ip.ip}:{ip.port}",
            "username": ip.username,
            "password": ip.password,
        }


def test_resolve_account_network_uses_bound_proxy(monkeypatch):
    fake_accounts = [{"account_id": "acc-1", "platform": "tiktok", "cookie_file": "tiktok_acc-1.json"}]
    fake_ip = SimpleNamespace(
        id="ip-1",
        ip="10.0.0.8",
        port=1080,
        protocol="socks5",
        status="available",
        username="user",
        password="pass",
    )
    monkeypatch.setattr("myUtils.cookie_manager.cookie_manager", _FakeCookieManager(fake_accounts), raising=False)
    monkeypatch.setattr(account_network, "get_ip_pool_service", lambda: _FakeIpPoolService(fake_ip))

    network = account_network.resolve_account_network("acc-1", platform="tiktok")

    assert network["mode"] == "bound_proxy"
    assert network["ip_id"] == "ip-1"
    assert network["proxy"]["server"] == "socks5://10.0.0.8:1080"
    assert network["disable_proxy"] is False


def test_resolve_account_network_keeps_bound_direct(monkeypatch):
    fake_accounts = [{"account_id": "acc-2", "platform": "tiktok", "cookie_file": "tiktok_acc-2.json"}]
    fake_ip = SimpleNamespace(
        id="ip-2",
        ip="127.0.0.1",
        port=0,
        protocol="direct",
        status="available",
        username=None,
        password=None,
    )
    monkeypatch.setattr("myUtils.cookie_manager.cookie_manager", _FakeCookieManager(fake_accounts), raising=False)
    monkeypatch.setattr(account_network, "get_ip_pool_service", lambda: _FakeIpPoolService(fake_ip))

    network = account_network.resolve_account_network("acc-2", platform="tiktok")

    assert network["mode"] == "bound_direct"
    assert network["proxy"] is None
    assert network["disable_proxy"] is True


def test_resolve_account_network_infers_from_cookie_file(monkeypatch):
    fake_accounts = [{"account_id": "acc-3", "platform": "tiktok", "cookie_file": "tiktok_acc-3.json"}]
    fake_ip = SimpleNamespace(
        id="ip-3",
        ip="10.0.0.9",
        port=2080,
        protocol="http",
        status="in_use",
        username=None,
        password=None,
    )
    monkeypatch.setattr("myUtils.cookie_manager.cookie_manager", _FakeCookieManager(fake_accounts), raising=False)
    monkeypatch.setattr(account_network, "get_ip_pool_service", lambda: _FakeIpPoolService(fake_ip))

    network = account_network.resolve_account_network(account_file="D:/tmp/tiktok_acc-3.json", platform="tiktok")

    assert network["account_id"] == "acc-3"
    assert network["mode"] == "bound_proxy"
    assert network["proxy"]["server"] == "http://10.0.0.9:2080"
    assert network["disable_proxy"] is False


def test_resolve_account_network_never_falls_back_when_bound_proxy_resolution_fails(monkeypatch):
    fake_accounts = [{"account_id": "acc-4", "platform": "douyin"}]
    fake_ip = SimpleNamespace(
        id="ip-4",
        ip="10.0.0.10",
        port=1080,
        protocol="socks5",
        status="available",
    )

    class FailingIpPoolService(_FakeIpPoolService):
        def get_playwright_proxy_config(self, ip):
            raise RuntimeError("adapter unavailable")

    monkeypatch.setattr("myUtils.cookie_manager.cookie_manager", _FakeCookieManager(fake_accounts), raising=False)
    monkeypatch.setattr(account_network, "get_ip_pool_service", lambda: FailingIpPoolService(fake_ip))

    import pytest

    with pytest.raises(RuntimeError, match="adapter unavailable"):
        account_network.resolve_account_network("acc-4", platform="douyin")
