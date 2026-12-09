import unittest
import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from fastapi_app.models.ip_pool import IPProtocol, IPStatus, ProxyIP
from fastapi_app.api.v1.ip_pool.router import _public_ip
from fastapi_app.services.ip_pool_service import IPPoolService


class _FakeResponse:
    def __init__(self, status_code: int):
        self.status_code = status_code
        self.text = ""

    def json(self):
        return {"ip": "203.0.113.10"}


class _FakeClient:
    def __init__(self, response: _FakeResponse, **_kwargs):
        self.response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def get(self, _url: str):
        return self.response


class _SequentialFakeClient(_FakeClient):
    def __init__(self, responses, **_kwargs):
        self.responses = iter(responses)

    async def get(self, _url: str):
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


class IPPoolHealthMetricsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = TemporaryDirectory()
        self.service = IPPoolService.__new__(IPPoolService)
        self.service.ip_pool_file = Path(self.temp_dir.name) / "ip_pool.json"
        self.service.ips = {}

    def tearDown(self):
        self.temp_dir.cleanup()

    async def test_successful_health_check_updates_success_rate_once(self):
        proxy = ProxyIP(ip="127.0.0.1", port=1080, protocol=IPProtocol.SOCKS5)
        self.service.ips[proxy.id] = proxy

        with (
            patch(
                "fastapi_app.services.ip_pool_service.httpx.AsyncClient",
                side_effect=lambda **kwargs: _FakeClient(_FakeResponse(200), **kwargs),
            ),
            patch.object(self.service, "_update_geolocation", new=AsyncMock()),
        ):
            healthy = await self.service.check_ip_health(proxy)

        self.assertTrue(healthy)
        self.assertEqual(proxy.total_used, 1)
        self.assertEqual(proxy.success_count, 1)
        self.assertEqual(proxy.fail_count, 0)
        self.assertEqual(proxy.success_rate, 100.0)

    async def test_geolocation_uses_verified_outbound_ip(self):
        proxy = ProxyIP(ip="127.0.0.1", port=1080, protocol=IPProtocol.SOCKS5)
        response = _FakeResponse(200)
        response.json = lambda: {
            "success": True,
            "country_code": "US",
            "region": "California",
            "city": "Los Angeles",
            "connection": {"isp": "NTT America, Inc."},
        }

        with patch(
            "fastapi_app.services.ip_pool_service.httpx.AsyncClient",
            side_effect=lambda **kwargs: _FakeClient(response, **kwargs),
        ):
            await self.service._update_geolocation(proxy, "203.0.113.10")

        self.assertEqual(proxy.country, "US")
        self.assertEqual(proxy.region, "California")
        self.assertEqual(proxy.city, "Los Angeles")
        self.assertEqual(proxy.isp, "NTT America, Inc.")
        self.assertEqual(proxy.outbound_ip, "203.0.113.10")
        self.assertIsNotNone(proxy.geo_checked_at)

    async def test_recent_geolocation_is_reused_for_same_outbound_ip(self):
        proxy = ProxyIP(
            ip="127.0.0.1",
            port=1080,
            protocol=IPProtocol.SOCKS5,
            country="US",
            outbound_ip="203.0.113.10",
            geo_checked_at=datetime.now(),
        )

        with patch("fastapi_app.services.ip_pool_service.httpx.AsyncClient") as client:
            await self.service._update_geolocation(proxy, "203.0.113.10")

        client.assert_not_called()

    async def test_fallback_health_check_updates_geolocation(self):
        proxy = ProxyIP(ip="127.0.0.1", port=1080, protocol=IPProtocol.SOCKS5)
        self.service.ips[proxy.id] = proxy
        fallback = _FakeResponse(200)
        fallback.json = lambda: {"origin": "203.0.113.10"}
        update_geolocation = AsyncMock()

        with (
            patch(
                "fastapi_app.services.ip_pool_service.httpx.AsyncClient",
                side_effect=lambda **kwargs: _SequentialFakeClient(
                    [RuntimeError("primary unavailable"), fallback], **kwargs
                ),
            ),
            patch.object(self.service, "_update_geolocation", new=update_geolocation),
        ):
            healthy = await self.service.check_ip_health(proxy)

        self.assertTrue(healthy)
        update_geolocation.assert_awaited_once_with(proxy, "203.0.113.10")

    async def test_failed_health_check_updates_failure_rate_once(self):
        proxy = ProxyIP(ip="127.0.0.1", port=1080, protocol=IPProtocol.SOCKS5)
        self.service.ips[proxy.id] = proxy

        with (
            patch(
                "fastapi_app.services.ip_pool_service.httpx.AsyncClient",
                side_effect=lambda **kwargs: _FakeClient(_FakeResponse(503), **kwargs),
            ),
            patch.object(self.service, "_check_with_publish_browser", new=AsyncMock(return_value=False)),
        ):
            healthy = await self.service.check_ip_health(proxy)

        self.assertFalse(healthy)
        self.assertEqual(proxy.total_used, 1)
        self.assertEqual(proxy.success_count, 0)
        self.assertEqual(proxy.fail_count, 1)
        self.assertEqual(proxy.success_rate, 0.0)

    def test_mark_ip_failed_persists_failure_details(self):
        proxy = ProxyIP(ip="192.0.2.10", port=8080, protocol=IPProtocol.HTTP)
        self.service.ips[proxy.id] = proxy

        with patch.object(self.service, "_save_ips") as save_ips:
            marked = self.service.mark_ip_failed(proxy.id, "TikTok浏览器出口验证失败")

        self.assertTrue(marked)
        self.assertEqual(proxy.status, IPStatus.FAILED)
        self.assertEqual(proxy.fail_count, 1)
        self.assertEqual(proxy.last_check_error, "TikTok浏览器出口验证失败")
        self.assertIsNotNone(proxy.last_check_at)
        self.assertIsNotNone(proxy.updated_at)
        save_ips.assert_called_once_with()
        self.assertFalse(self.service.mark_ip_failed("missing-ip", "unavailable"))

    def test_update_ip_note_trims_and_persists(self):
        proxy = ProxyIP(ip="192.0.2.20", port=8080, note="旧备注")
        self.service.ips[proxy.id] = proxy

        with patch.object(self.service, "_save_ips") as save_ips:
            updated = self.service.update_ip_note(proxy.id, "  东京住宅线路  ")

        self.assertIs(updated, proxy)
        self.assertEqual(proxy.note, "东京住宅线路")
        self.assertIsNotNone(proxy.updated_at)
        save_ips.assert_called_once_with()
        self.assertIsNone(self.service.update_ip_note("missing-ip", "备注"))

    async def test_direct_connection_is_not_included_in_proxy_health_metrics(self):
        direct = ProxyIP(ip="127.0.0.1", port=0, protocol=IPProtocol.DIRECT)
        self.service.ips[direct.id] = direct

        healthy = await self.service.check_ip_health(direct)

        self.assertTrue(healthy)
        self.assertEqual(direct.total_used, 0)
        self.assertEqual(direct.success_count, 0)
        self.assertEqual(direct.fail_count, 0)

    def test_public_ip_response_excludes_credentials(self):
        proxy = ProxyIP(
            ip="127.0.0.1",
            port=1080,
            protocol=IPProtocol.VMESS,
            username="secret-user",
            password="secret-password",
            vmess_uuid="secret-uuid",
        )

        data = _public_ip(proxy)

        self.assertNotIn("username", data)
        self.assertNotIn("password", data)
        self.assertNotIn("vmess_uuid", data)
        self.assertTrue(data["has_auth"])
        self.assertTrue(data["has_vmess_uuid"])

    def test_legacy_ip_pool_is_migrated_without_overwriting_target(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            legacy = root / "data" / "ip_pool.json"
            target = root / "ip_pool.json"
            legacy.parent.mkdir(parents=True)
            legacy.write_text(json.dumps([{"ip": "192.0.2.1", "port": 8080}]), encoding="utf-8")

            service = IPPoolService.__new__(IPPoolService)
            service.ip_pool_file = target
            with patch("fastapi_app.services.ip_pool_service.Path", wraps=Path) as path_class:
                path_class.side_effect = lambda value: legacy if value == "data/ip_pool.json" else Path(value)
                service._migrate_legacy_ip_pool()

            self.assertEqual(target.read_text(encoding="utf-8"), legacy.read_text(encoding="utf-8"))

            target.write_text("keep-current", encoding="utf-8")
            service._migrate_legacy_ip_pool()
            self.assertEqual(target.read_text(encoding="utf-8"), "keep-current")


if __name__ == "__main__":
    unittest.main()
