import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi_app.api.v1.accounts.router import router as accounts_router
from myUtils.cookie_manager import CookieManager


class AccountInvalidCleanupTests(unittest.TestCase):
    def test_invalid_route_is_registered_before_dynamic_delete_route(self):
        delete_paths = [
            route.path
            for route in accounts_router.routes
            if "DELETE" in getattr(route, "methods", set())
        ]

        self.assertLess(
            delete_paths.index("/invalid"),
            delete_paths.index("/{account_id}"),
        )

    def test_delete_invalid_accounts_includes_expired_login_status(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
            root = Path(temp_dir)
            db_path = root / "cookie_store.db"
            manager = CookieManager(storage_path=db_path)
            manager.cookies_dir = root / "cookiesFile"
            manager.cookies_dir.mkdir(parents=True, exist_ok=True)

            for name in ("valid.json", "expired.json", "bad-status.json"):
                (manager.cookies_dir / name).write_text("{}", encoding="utf-8")

            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    """
                    INSERT INTO cookie_accounts (
                        account_id, platform, platform_code, name, status,
                        cookie_file, last_checked, avatar, original_name,
                        note, user_id, login_status
                    ) VALUES
                    ('valid-account', 'douyin', 3, 'valid', 'valid', 'valid.json', NULL, NULL, NULL, NULL, 'valid', 'logged_in'),
                    ('expired-login', 'douyin', 3, 'expired', 'valid', 'expired.json', NULL, NULL, NULL, NULL, 'expired', 'session_expired'),
                    ('bad-status', 'douyin', 3, 'bad', 'expired', 'bad-status.json', NULL, NULL, NULL, NULL, 'bad', 'unknown')
                    """
                )
                conn.commit()

            with patch("myUtils.browser_context.persistent_browser_manager.cleanup_user_data", return_value=True):
                deleted = manager.delete_invalid_accounts()

            self.assertEqual(deleted, 2)
            with sqlite3.connect(db_path) as conn:
                rows = conn.execute(
                    "SELECT account_id FROM cookie_accounts ORDER BY account_id"
                ).fetchall()
            self.assertEqual([row[0] for row in rows], ["valid-account"])


if __name__ == "__main__":
    unittest.main()
