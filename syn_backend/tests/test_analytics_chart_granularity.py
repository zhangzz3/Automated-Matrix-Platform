from pathlib import Path

from myUtils.analytics_db import ensure_analytics_schema, get_chart_data, insert_video_analytics


def _insert(db_path: Path, publish_date: str, plays: int) -> None:
    insert_video_analytics(db_path, {
        "platform": "channels",
        "account_id": "account-test",
        "video_id": f"video-{publish_date}",
        "publish_date": publish_date,
        "play_count": plays,
    })


def test_chart_groups_timestamped_records_by_calendar_day(tmp_path):
    db_path = tmp_path / "analytics.db"
    ensure_analytics_schema(db_path)
    _insert(db_path, "2026-07-03 09:10:00", 100)
    _insert(db_path, "2026-07-03 18:20:00", 200)
    _insert(db_path, "2026-07-04 10:00:00", 50)

    result = get_chart_data(db_path, granularity="day")

    assert result == [
        {"date": "2026-07-03", "playCount": 300, "likeCount": 0, "commentCount": 0, "collectCount": 0},
        {"date": "2026-07-04", "playCount": 50, "likeCount": 0, "commentCount": 0, "collectCount": 0},
    ]


def test_chart_supports_week_month_and_year_buckets(tmp_path):
    db_path = tmp_path / "analytics.db"
    ensure_analytics_schema(db_path)
    _insert(db_path, "2026-07-03 09:10:00", 100)
    _insert(db_path, "2026-07-04 18:20:00", 200)
    _insert(db_path, "2026-08-01 10:00:00", 50)

    weekly = get_chart_data(db_path, granularity="week")
    monthly = get_chart_data(db_path, granularity="month")
    yearly = get_chart_data(db_path, granularity="year")

    assert weekly == [
        {"date": "2026-06-29", "playCount": 300, "likeCount": 0, "commentCount": 0, "collectCount": 0},
        {"date": "2026-07-27", "playCount": 50, "likeCount": 0, "commentCount": 0, "collectCount": 0},
    ]
    assert monthly == [
        {"date": "2026-07-01", "playCount": 300, "likeCount": 0, "commentCount": 0, "collectCount": 0},
        {"date": "2026-08-01", "playCount": 50, "likeCount": 0, "commentCount": 0, "collectCount": 0},
    ]
    assert yearly == [
        {"date": "2026-01-01", "playCount": 350, "likeCount": 0, "commentCount": 0, "collectCount": 0},
    ]
