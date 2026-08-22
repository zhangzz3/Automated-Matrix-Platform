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
