import json
from pathlib import Path
from unittest.mock import patch

import pytest

from fastapi_app.api.v1.accounts.router import _persist_tiktok_avatar_refresh
from fastapi_app.core.exceptions import BadRequestException


def test_persist_tiktok_avatar_refresh_updates_cookie_and_account(tmp_path: Path):
    cookie_path = tmp_path / "tiktok_user.json"
    storage_state = {
        "cookies": [{"name": "sessionid", "value": "valid"}],
        "user_info": {"avatar": "https://old.example/avatar.png"},
    }
    cookie_path.write_text(json.dumps(storage_state), encoding="utf-8")

    with patch(
        "fastapi_app.api.v1.accounts.router.cookie_manager.update_account",
        return_value=True,
    ) as update_account:
        changed = _persist_tiktok_avatar_refresh(
            "account-1",
            cookie_path,
            storage_state,
            "https://cdn.example/new-avatar.png",
        )

    assert changed is True
    assert update_account.call_args.kwargs == {"avatar": "https://cdn.example/new-avatar.png"}
    saved = json.loads(cookie_path.read_text(encoding="utf-8"))
    assert saved["user_info"]["avatar"] == "https://cdn.example/new-avatar.png"


def test_persist_tiktok_avatar_refresh_rejects_invalid_avatar_url(tmp_path: Path):
    storage_state = {"cookies": [], "user_info": {"avatar": "https://old.example/avatar.png"}}

    with pytest.raises(BadRequestException):
        _persist_tiktok_avatar_refresh(
            "account-1",
            tmp_path / "tiktok_user.json",
            storage_state,
            "data:image/png;base64,invalid",
        )
