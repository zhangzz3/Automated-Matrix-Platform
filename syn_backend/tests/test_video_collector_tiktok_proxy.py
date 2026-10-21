import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from myUtils import video_collector as collector_module
from myUtils.video_collector import VideoDataCollector


class TikTokCollectorProxyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.collector = VideoDataCollector.__new__(VideoDataCollector)

    def test_bound_proxy_is_resolved_from_account_ip_pool(self):
        bound_ip = SimpleNamespace(
            id="ip-1",
            protocol="vmess",
            status="available",
        )
        service = MagicMock()
        service.get_ip_for_account.return_value = bound_ip
        service.get_playwright_proxy_config.return_value = {
            "server": "socks5://127.0.0.1:27848"
        }

        with patch(
            "myUtils.account_network.get_ip_pool_service",
            return_value=service,
        ):
            network = self.collector._resolve_tiktok_collection_network("account-1")

        self.assertEqual(network["mode"], "bound_proxy")
        self.assertEqual(network["ip_id"], "ip-1")
        self.assertEqual(network["proxy"]["server"], "socks5://127.0.0.1:27848")

    def test_unbound_account_uses_explicit_local_direct_mode(self):
        service = MagicMock()
        service.get_ip_for_account.return_value = None

        with (
            patch(
                "myUtils.account_network.get_ip_pool_service",
                return_value=service,
            ),
            patch.object(
                self.collector,
                "_detect_local_proxy",
                return_value={"server": "http://127.0.0.1:7890"},
            ) as detect_local_proxy,
        ):
            network = self.collector._resolve_tiktok_collection_network("account-2")

        detect_local_proxy.assert_not_called()
        self.assertEqual(network["mode"], "unbound_direct")
        self.assertIsNone(network["proxy"])

    async def test_bound_proxy_outbound_ip_is_verified(self):
        response = SimpleNamespace(status=200)
        body = MagicMock()
        body.inner_text = AsyncMock(return_value='{"ip":"203.0.113.8"}')
        page = MagicMock()
        page.goto = AsyncMock(return_value=response)
        page.locator.return_value = body
        page.close = AsyncMock()
        context = MagicMock()
        context.new_page = AsyncMock(return_value=page)

        outbound_ip = await self.collector._verify_tiktok_collection_outbound_ip(
            context,
            {"mode": "bound_proxy", "ip_id": "ip-1"},
            "account-1",
        )

        self.assertEqual(outbound_ip, "203.0.113.8")
        page.close.assert_awaited_once()

    async def test_collection_launch_uses_bound_proxy_without_direct_retry(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cookie_path = Path(temp_dir) / "account.json"
            cookie_path.write_text('{"cookies":[],"origins":[]}', encoding="utf-8")

            chromium = MagicMock()
            chromium.launch = AsyncMock(side_effect=RuntimeError("proxy connect failed"))
            playwright = SimpleNamespace(chromium=chromium)

            class PlaywrightContext:
                async def __aenter__(self):
                    return playwright

                async def __aexit__(self, exc_type, exc, tb):
                    return False

            with (
                patch.object(self.collector, "_resolve_cookie_path", return_value=cookie_path),
                patch.object(
                    self.collector,
                    "_resolve_tiktok_collection_network",
                    return_value={
                        "mode": "bound_proxy",
                        "ip_id": "ip-1",
                        "proxy": {"server": "socks5://127.0.0.1:27848"},
                    },
                ),
                patch.object(collector_module, "async_playwright", return_value=PlaywrightContext()),
            ):
                result = await self.collector.collect_tiktok_data("account.json", "account-1")

        self.assertFalse(result["success"])
        self.assertEqual(result["network_mode"], "bound_proxy")
        self.assertIn("proxy connect failed", result["error"])
        chromium.launch.assert_awaited_once()
        self.assertEqual(
            chromium.launch.await_args.kwargs["proxy"]["server"],
            "socks5://127.0.0.1:27848",
        )


if __name__ == "__main__":
    unittest.main()
