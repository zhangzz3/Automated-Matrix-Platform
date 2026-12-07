from datetime import datetime

from myUtils.analytics_db import (
    ensure_analytics_schema,
    get_analytics_videos,
    get_chart_data,
    get_instagram_daily_deltas,
    read_instagram_history_progress,
    save_instagram_history_progress,
    upsert_video_analytics_by_key,
)
from platforms.instagram.analytics import _normalize_media


def test_own_carousel_and_reel_keep_unavailable_metrics_null(tmp_path):
    owner = {"pk": "42"}
    post = _normalize_media(
        {"code": "Post_1", "user": owner, "like_count": 0, "comment_count": 3},
        "42", reel=False,
    )
    assert post and post["like_count"] == 0 and post["play_count"] is None
    assert _normalize_media({"code": "Other", "user": owner}, "43", reel=False) is None

    date = "2026-11-20"
    reel = _normalize_media({
        "code": "Reel_1", "user": owner, "taken_at": int(datetime.fromisoformat(f"{date}T12:00:00+08:00").timestamp()),
        "play_count": 9, "like_count": 1,
    }, "42", reel=True)
    assert reel and reel["video_url"].endswith("/reel/Reel_1/")

    path = tmp_path / "analytics.db"
    ensure_analytics_schema(path)
    for item in (post, reel):
        upsert_video_analytics_by_key(path, platform="instagram", video_id=item["video_id"], data=item)
    assert len(get_analytics_videos(path, platforms=["instagram"])) == 2
    assert len(get_analytics_videos(path, end_date=date, platforms=["instagram"])) == 1
    chart = get_chart_data(path, platforms=["instagram"])
    assert [(item["date"], item["playCount"]) for item in chart] == [(date, 9)]


def test_daily_deltas_require_adjacent_dates_and_use_latest_known_counts(tmp_path):
    path = tmp_path / "analytics.db"
    ensure_analytics_schema(path)

    def record(day, plays, likes):
        upsert_video_analytics_by_key(
            path, platform="instagram", video_id="same",
            data={"account_id": "account", "play_count": plays, "like_count": likes},
            snapshot_day=day,
        )

    record("2026-11-18", 10, 2)
    record("2026-11-19", 14, 3)
    record("2026-11-19", None, 5)
    record("2026-11-21", 30, 7)
    deltas = get_instagram_daily_deltas(path, account_ids=["account"], start_date="2026-11-19")
    assert deltas == [{"date": "2026-11-19", "playCount": 4, "likeCount": 3,
                       "commentCount": None, "collectCount": None}]


def test_history_checkpoint_preserves_newer_progress(tmp_path):
    path = tmp_path / "analytics.db"
    ensure_analytics_schema(path)
    original = read_instagram_history_progress(path, "account")
    save_instagram_history_progress(path, "account", original, {"posts": {"last_code": "newer"}})
    save_instagram_history_progress(path, "account", original, {"posts": {"last_code": "stale"}})
    assert "newer" in read_instagram_history_progress(path, "account")
