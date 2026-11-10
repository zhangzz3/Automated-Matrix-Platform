import asyncio
import importlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from fastapi_app.services.error_screenshot_service import (
    ScreenshotForbidden,
    ScreenshotNotFound,
    ScreenshotTooLarge,
    load_error_screenshot,
)

link_service_module = importlib.import_module("fastapi_app.services.douyin_link_search_service")
search_service_module = importlib.import_module(
    "fastapi_app.services.douyin_search_outreach_service"
)
link_router_module = importlib.import_module("fastapi_app.api.v1.douyin_link_search.router")
search_router_module = importlib.import_module(
    "fastapi_app.api.v1.douyin_search_outreach.router"
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"0" * 32


class ErrorScreenshotServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.error_dir = self.root / "logs" / "module_errors"
        self.error_dir.mkdir(parents=True)
        self.screenshot = self.error_dir / "run_1.png"
        self.screenshot.write_bytes(PNG_BYTES)

    def test_valid_screenshot(self):
        data = load_error_screenshot(str(self.screenshot), self.error_dir)
        self.assertEqual(data["name"], "run_1.png")
        self.assertEqual(data["content_type"], "image/png")
        self.assertTrue(data["data_url"].startswith("data:image/png;base64,"))

    def test_logs_file_is_rejected(self):
        log_file = self.root / "logs" / "fastapi_app.log"
        log_file.write_text("secret", encoding="utf-8")
        with self.assertRaises(ScreenshotForbidden):
            load_error_screenshot(str(log_file), self.error_dir)

    def test_other_module_screenshot_is_rejected(self):
        other = self.root / "logs" / "other_module_errors"
        other.mkdir()
        other_file = other / "run_2.png"
        other_file.write_bytes(PNG_BYTES)
        with self.assertRaises(ScreenshotForbidden):
            load_error_screenshot(str(other_file), self.error_dir)

    def test_traversal_is_rejected(self):
        with self.assertRaises(ScreenshotForbidden):
            load_error_screenshot(str(self.error_dir / ".." / ".." / "etc" / "passwd"), self.error_dir)

    def test_non_png_is_rejected(self):
        text_file = self.error_dir / "note.txt"
        text_file.write_text("not an image", encoding="utf-8")
        with self.assertRaises(ScreenshotNotFound):
            load_error_screenshot(str(text_file), self.error_dir)

    def test_png_suffix_with_invalid_signature_is_rejected(self):
        fake_png = self.error_dir / "fake.png"
        fake_png.write_bytes(b"not a png file")
        with self.assertRaises(ScreenshotNotFound):
            load_error_screenshot(str(fake_png), self.error_dir)

    def test_invalid_path_characters_are_controlled(self):
        with self.assertRaises(ScreenshotForbidden):
            load_error_screenshot("bad\x00path.png", self.error_dir)

    def test_oversized_screenshot_is_rejected(self):
        with self.assertRaises(ScreenshotTooLarge):
            load_error_screenshot(str(self.screenshot), self.error_dir, max_bytes=8)

    def test_missing_screenshot_is_rejected(self):
        with self.assertRaises(ScreenshotNotFound):
            load_error_screenshot(str(self.error_dir / "missing.png"), self.error_dir)

    def test_symlink_escape_is_rejected(self):
        outside = self.root / "outside.png"
        outside.write_bytes(PNG_BYTES)
        link = self.error_dir / "escape.png"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlink not permitted on this platform")
        with self.assertRaises(ScreenshotForbidden):
            load_error_screenshot(str(link), self.error_dir)


class ScreenshotRouterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.error_dir = self.root / "logs" / "module_errors"
        self.error_dir.mkdir(parents=True)
        self.screenshot = self.error_dir / "run_1.png"
        self.screenshot.write_bytes(PNG_BYTES)

    def test_link_router_returns_data_url(self):
        with patch.object(link_service_module, "ERROR_DIR", self.error_dir):
            response = asyncio.run(
                link_router_module.get_error_screenshot(path=str(self.screenshot))
            )
        self.assertTrue(response.success)
        self.assertEqual(response.data["content_type"], "image/png")

    def test_link_router_rejects_other_module_path(self):
        other = self.root / "logs" / "douyin_search_outreach_errors"
        other.mkdir()
        other_file = other / "run_2.png"
        other_file.write_bytes(PNG_BYTES)
        with patch.object(link_service_module, "ERROR_DIR", self.error_dir):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    link_router_module.get_error_screenshot(path=str(other_file))
                )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_search_router_returns_data_url(self):
        with patch.object(search_service_module, "ERROR_DIR", self.error_dir):
            response = asyncio.run(
                search_router_module.get_error_screenshot(path=str(self.screenshot))
            )
        self.assertTrue(response.success)
        self.assertEqual(response.data["content_type"], "image/png")

    def test_search_router_rejects_non_png(self):
        text_file = self.error_dir / "note.txt"
        text_file.write_text("no", encoding="utf-8")
        with patch.object(search_service_module, "ERROR_DIR", self.error_dir):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    search_router_module.get_error_screenshot(path=str(text_file))
                )
        self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
