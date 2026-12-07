from datetime import datetime, timezone

import pytest

from platforms.instagram import publish_state


def test_pending_attempt_blocks_resubmission_and_requires_unique_new_post(tmp_path, monkeypatch):
    monkeypatch.setattr(publish_state.settings, "DATABASE_PATH", str(tmp_path / "publish.db"))
    data = {"platform": 7, "file_id": "7", "account_id": "account"}
    publish_state.begin_attempt("original", data, "test caption", "post", 3, {"old"})
    assert publish_state.blocking_attempt(data) == "original"
    with pytest.raises(RuntimeError):
        publish_state.begin_attempt("retry", data, "test caption", "post", 3, {"old"})
    attempt = publish_state.get_attempt("original")
    date = datetime.fromtimestamp(attempt["submitted_at"], timezone.utc).isoformat()
    def item(code, count):
        return {"video_id": code, "publish_date": date, "title": "test caption",
                "raw_data": {"media_type": "post", "media_count": count}}

    candidates = [item("old", 3), item("wrong_count", 2), item("new", 3)]
    assert publish_state.match_new_post(attempt, candidates)["video_id"] == "new"
    assert publish_state.match_new_post(attempt, candidates + [item("also_new", 3)]) is None
    assert publish_state.finish_attempt("original", {"success": True, "video_id": "new"})
    assert not publish_state.blocking_attempt(data)
