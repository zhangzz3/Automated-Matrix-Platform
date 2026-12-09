import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi_app.models.ip_pool import IPProtocol, ProxyIP
from fastapi_app.services.vmess_adapter_service import VMessAdapterError, VMessAdapterService


def _vmess_ip() -> ProxyIP:
    return ProxyIP(
        id="node-1",
        ip="203.0.113.10",
        port=60849,
        protocol=IPProtocol.VMESS,
        vmess_uuid="1b0ff649-1d81-4f2c-baa4-e94ca3b93b38",
    )


class VMessAdapterServiceTests(unittest.TestCase):
    def test_authenticated_socks_config_only_routes_to_original_upstream(self):
        ip = ProxyIP(ip="proxy.example.test", port=1080, protocol="socks5", username="test-user", password="test-pass")
        config = VMessAdapterService._build_xray_config(ip, 25000)
        self.assertEqual(config["inbounds"][0]["listen"], "127.0.0.1")
        self.assertFalse(config["inbounds"][0]["settings"]["udp"])
        self.assertEqual(config["outbounds"], [{"protocol": "socks", "settings": {"servers": [{
            "address": "proxy.example.test", "port": 1080,
            "users": [{"user": "test-user", "pass": "test-pass"}],
        }]}}])

    def test_socks_adapter_returns_no_credentials_to_browser(self):
        service = VMessAdapterService()
        ip = ProxyIP(id="socks-test", ip="proxy.example.test", port=1080, protocol="socks5", username="test-user", password="test-pass")
        process = SimpleNamespace(poll=MagicMock(return_value=None))
        service._adapters[ip.id] = (process, 25000)
        with patch.object(service, "_is_socks5_ready", return_value=True):
            self.assertEqual(service.ensure_running(ip), {"server": "socks5://127.0.0.1:25000"})
        service._adapters.clear()

    def test_pool_adapts_only_authenticated_socks_and_propagates_failures(self):
        from fastapi_app.services.ip_pool_service import IPPoolService
        service = IPPoolService.__new__(IPPoolService)
        ip = ProxyIP(ip="proxy.example.test", port=1080, protocol="socks5", username="test-user", password="test-pass")
        with patch("fastapi_app.services.ip_pool_service.vmess_adapter_service.ensure_running", return_value={"server": "socks5://127.0.0.1:25000"}) as adapt:
            self.assertEqual(service.get_playwright_proxy_config(ip), {"server": "socks5://127.0.0.1:25000"})
            adapt.assert_called_once_with(ip)
        with patch("fastapi_app.services.ip_pool_service.vmess_adapter_service.ensure_running", side_effect=VMessAdapterError("adapter unavailable")):
            with self.assertRaisesRegex(VMessAdapterError, "adapter unavailable"):
                service.get_playwright_proxy_config(ip)
        ip.username = None
        ip.password = None
        self.assertEqual(service.get_playwright_proxy_config(ip), {"server": "socks5://proxy.example.test:1080"})

    def test_ensure_running_reuses_only_ready_socks_adapter(self):
        service = VMessAdapterService()
        process = SimpleNamespace(poll=MagicMock(return_value=None))
        service._adapters["node-1"] = (process, 27848)

        with patch.object(service, "_is_socks5_ready", return_value=True):
            proxy = service.ensure_running(_vmess_ip())

        self.assertEqual(proxy, {"server": "socks5://127.0.0.1:27848"})
        process.poll.assert_called_once_with()

    def test_ensure_route_restarts_once_then_returns_verified_proxy(self):
        service = VMessAdapterService()
        ip = _vmess_ip()
        process = SimpleNamespace()
        service._adapters[ip.id] = (process, 27848)

        with (
            patch.object(
                service,
                "ensure_running",
                side_effect=[
                    {"server": "socks5://127.0.0.1:27848"},
                    {"server": "socks5://127.0.0.1:1080"},
                ],
            ) as ensure_running,
            patch.object(
                service,
                "_can_connect_through_socks5",
                side_effect=[False, True],
            ) as route_check,
            patch.object(service, "stop") as stop,
        ):
            def refresh_adapter(node_id):
                service._adapters[node_id] = (process, 1080)

            stop.side_effect = refresh_adapter
            proxy = service.ensure_route(ip, "www.douyin.com")

        self.assertEqual(proxy, {"server": "socks5://127.0.0.1:1080"})
        self.assertEqual(ensure_running.call_count, 2)
        self.assertEqual(route_check.call_count, 2)
        stop.assert_called_once_with(ip.id)

    def test_ensure_route_fails_closed_after_two_failed_checks(self):
        service = VMessAdapterService()
        ip = _vmess_ip()
        service._adapters[ip.id] = (SimpleNamespace(), 27848)

        with (
            patch.object(
                service,
                "ensure_running",
                return_value={"server": "socks5://127.0.0.1:27848"},
            ),
            patch.object(service, "_can_connect_through_socks5", return_value=False),
            patch.object(service, "stop"),
        ):
            with self.assertRaisesRegex(VMessAdapterError, "无法连接 www.douyin.com:443"):
                service.ensure_route(ip, "www.douyin.com")


if __name__ == "__main__":
    unittest.main()
