import importlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

warmup = importlib.import_module("fastapi_app.api.v1.account_warmup.router")


class AccountWarmupStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="warmup-store-test-")
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "account_warmup.json"
        self.backup = self.path.with_suffix(".json.bak")
        self.data_path = patch.object(warmup, "DATA_PATH", self.path)
        self.data_path.start()
        self.addCleanup(self.data_path.stop)

    def test_new_store_has_valid_backup(self):
        store = warmup._load_store()
        self.assertEqual(store["personas"], [])
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")),
                         json.loads(self.backup.read_text(encoding="utf-8")))

    def test_normal_save_retains_previous_good_snapshot(self):
        store = warmup._load_store()
        store["personas"].append({"id": "p1"})
        warmup._save_store(store)
        self.assertEqual(warmup._load_store()["personas"], [{"id": "p1"}])
        self.assertEqual(json.loads(self.backup.read_text(encoding="utf-8"))["personas"], [])

    def test_failed_replace_keeps_old_store_and_removes_temporary_files(self):
        store = warmup._load_store()
        before = self.path.read_bytes()
        store["personas"].append({"id": "not-committed"})
        replace = warmup.os.replace

        def fail_main(source, destination):
            if Path(destination) == self.path:
                raise OSError("injected interrupted save")
            return replace(source, destination)

        with patch.object(warmup.os, "replace", side_effect=fail_main):
            with self.assertRaises(OSError):
                warmup._save_store(store)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(warmup._load_store()["personas"], [])
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_failed_flush_never_truncates_live_data(self):
        store = warmup._load_store()
        before = self.path.read_bytes()
        with patch.object(warmup.os, "fsync", side_effect=OSError("disk write failure")):
            with self.assertRaises(OSError):
                warmup._save_store(store)
        self.assertEqual(self.path.read_bytes(), before)

    def test_serialization_error_never_touches_live_data(self):
        store = warmup._load_store()
        before = self.path.read_bytes()
        store["bad"] = object()
        with self.assertRaises(TypeError):
            warmup._save_store(store)
        self.assertEqual(self.path.read_bytes(), before)

    def test_empty_or_malformed_store_recovers_backup_and_preserves_evidence(self):
        for bad in (b"", b'{"personas":', b'{"personas": {}}'):
            with self.subTest(bad=bad):
                self.backup.write_text(json.dumps({"personas": [{"id": "saved"}]}), encoding="utf-8")
                self.path.write_bytes(bad)
                restored = warmup._load_store()
                self.assertEqual(restored["personas"], [{"id": "saved"}])
                preserved = list(self.path.parent.glob("account_warmup.corrupt-*.json"))
                self.assertTrue(any(path.read_bytes() == bad for path in preserved))
                self.assertEqual(json.loads(self.backup.read_text(encoding="utf-8"))["personas"],
                                 [{"id": "saved"}])

    def test_missing_store_recovers_backup_instead_of_resetting(self):
        self.backup.write_text(json.dumps({"records": [{"id": "r1"}]}), encoding="utf-8")
        self.assertEqual(warmup._load_store()["records"], [{"id": "r1"}])
        self.assertTrue(self.path.exists())

    def test_no_valid_backup_does_not_silently_erase_bad_data(self):
        for bad in (b"", b"damaged"):
            with self.subTest(bad=bad):
                self.path.write_bytes(bad)
                self.backup.write_bytes(b"also damaged")
                with self.assertRaises(HTTPException) as error:
                    warmup._load_store()
                self.assertEqual(error.exception.status_code, 500)
                self.assertEqual(self.path.read_bytes(), bad)
                self.assertEqual(self.backup.read_bytes(), b"also damaged")

    def test_legacy_store_remains_compatible(self):
        self.path.write_text('{"personas": [], "records": []}', encoding="utf-8")
        store = warmup._load_store()
        self.assertEqual(store["bindings"], [])
        self.assertEqual(store["settings"], {})

    def test_personas_api_recovers_empty_file_without_manual_deletion(self):
        self.backup.write_text(
            json.dumps({"personas": [{"id": "saved-persona", "name": "Saved"}]}),
            encoding="utf-8",
        )
        self.path.write_bytes(b"")
        app = FastAPI()
        app.include_router(warmup.router, prefix="/api/v1")
        with TestClient(app) as client:
            response = client.get("/api/v1/account-warmup/personas")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"][0]["id"], "saved-persona")
        self.assertTrue(list(self.path.parent.glob("account_warmup.corrupt-*.json")))

    def test_personas_api_explains_unrecoverable_file_and_preserves_it(self):
        self.path.write_bytes(b"")
        app = FastAPI()
        app.include_router(warmup.router, prefix="/api/v1")
        with TestClient(app) as client:
            response = client.get("/api/v1/account-warmup/personas")
        self.assertEqual(response.status_code, 500)
        self.assertIn("原文件已保留", response.json()["detail"])
        self.assertEqual(self.path.read_bytes(), b"")
        self.assertFalse(self.backup.exists())
