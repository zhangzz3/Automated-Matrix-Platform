import asyncio
import json

import pytest

from fastapi_app.core import account_cleanup_scheduler as cleanup_scheduler
from myUtils.cookie_persistence import atomic_write_json, restore_json_backup, save_storage_state_atomically


def test_atomic_cookie_write_keeps_valid_backup_and_restores_missing_file(tmp_path):
    target = tmp_path / "xiaohongshu_18426118362.json"
    payload = {"cookies": [{"name": "web_session", "value": "first"}], "origins": []}

    atomic_write_json(target, payload)

    backup = target.with_name(f"{target.name}.backup")
    assert json.loads(target.read_text(encoding="utf-8")) == payload
    assert json.loads(backup.read_text(encoding="utf-8")) == payload

    target.unlink()
    assert restore_json_backup(target) is True
    assert json.loads(target.read_text(encoding="utf-8")) == payload


def test_failed_cookie_serialization_does_not_replace_existing_file(tmp_path):
    target = tmp_path / "xiaohongshu_account.json"
    original = {"cookies": [{"name": "web_session", "value": "original"}]}
    atomic_write_json(target, original)

    with pytest.raises(TypeError):
        atomic_write_json(target, {"cookies": {object()}})

    assert json.loads(target.read_text(encoding="utf-8")) == original


def test_empty_storage_state_does_not_replace_existing_cookie(tmp_path):
    target = tmp_path / "xiaohongshu_account.json"
    original = {"cookies": [{"name": "web_session", "value": "original"}]}
    atomic_write_json(target, original)

    class EmptyContext:
        async def storage_state(self):
            return {"cookies": [], "origins": []}

    with pytest.raises(ValueError):
        asyncio.run(save_storage_state_atomically(EmptyContext(), target))

    assert json.loads(target.read_text(encoding="utf-8")) == original


def test_scheduled_cleanup_is_audit_only(monkeypatch):
    calls = []

    def fake_cleanup(dry_run):
        calls.append(dry_run)
        return {"cookies": {"deleted": 0, "kept": 1}}

    monkeypatch.setattr(cleanup_scheduler, "cleanup_all_account_data", fake_cleanup)
    scheduler = cleanup_scheduler.AccountCleanupScheduler(interval_hours=6)

    asyncio.run(scheduler._execute_cleanup())

    assert calls == [True]


def test_scheduler_waits_before_first_audit(monkeypatch):
    events = []
    scheduler = cleanup_scheduler.AccountCleanupScheduler(interval_hours=6)
    scheduler._running = True

    async def fake_sleep(seconds):
        events.append(("sleep", seconds))
        scheduler._running = False

    async def fake_cleanup():
        events.append(("cleanup", None))

    monkeypatch.setattr(cleanup_scheduler.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(scheduler, "_execute_cleanup", fake_cleanup)

    asyncio.run(scheduler._run_scheduler())

    assert events == [("sleep", 6 * 3600)]
