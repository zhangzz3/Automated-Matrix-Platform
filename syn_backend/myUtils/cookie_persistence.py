import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any


def _backup_path(target: Path) -> Path:
    return target.with_name(f"{target.name}.backup")


def _write_text_atomically(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temp_path.open("w", encoding="utf-8") as fp:
            fp.write(text)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(temp_path, target)
    finally:
        temp_path.unlink(missing_ok=True)


def atomic_write_json(target: Path, payload: Any, *, keep_backup: bool = True) -> Path:
    target = Path(target)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    json.loads(text)
    _write_text_atomically(target, text)

    if keep_backup:
        backup = _backup_path(target)
        backup_temp = backup.with_name(f".{backup.name}.{uuid.uuid4().hex}.tmp")
        try:
            shutil.copy2(target, backup_temp)
            json.loads(backup_temp.read_text(encoding="utf-8"))
            os.replace(backup_temp, backup)
        finally:
            backup_temp.unlink(missing_ok=True)
    return target


def restore_json_backup(target: Path) -> bool:
    target = Path(target)
    if target.exists():
        return True

    backup = _backup_path(target)
    if not backup.is_file():
        return False

    try:
        payload = json.loads(backup.read_text(encoding="utf-8"))
        atomic_write_json(target, payload, keep_backup=False)
        return True
    except Exception:
        return False


async def save_storage_state_atomically(context: Any, target: Path, *, require_cookies: bool = True) -> Path:
    state = await context.storage_state()
    if not isinstance(state, dict):
        raise ValueError("Playwright storage_state must be a JSON object")

    cookies = state.get("cookies")
    if require_cookies and (not isinstance(cookies, list) or not cookies):
        raise ValueError("Refusing to replace cookie file with an empty storage_state")

    return atomic_write_json(Path(target), state)
