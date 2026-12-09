import asyncio
import importlib
import sqlite3
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from myUtils import batch_publish_service as batch_publish_module
from myUtils.batch_publish_service import BatchPublishService
from myUtils.platform_metadata_adapter import PlatformMetadataAdapter
from myUtils.user_info_sync_scheduler import UserInfoSyncScheduler
from platforms.tiktok import upload as tiktok_upload_module


def _prepare_publish_service(monkeypatch, tmp_path, uploader_result):
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")

    class FakeUploader:
        async def upload(self, **_kwargs):
            return uploader_result

    monkeypatch.setattr(
        batch_publish_module,
        "get_uploader_by_platform_code",
        lambda _platform: FakeUploader(),
    )
    monkeypatch.setattr(batch_publish_module, "resolve_cookie_file", lambda path: path)
    monkeypatch.setattr(batch_publish_module, "resolve_video_file", lambda path: str(path))
    monkeypatch.setattr(batch_publish_module.cookie_manager, "get_account_by_id", lambda _account_id: {})
    monkeypatch.setattr(batch_publish_module.cookie_manager, "update_account", lambda *args, **kwargs: None)

    service = BatchPublishService()
    monkeypatch.setattr(
        service,
        "_resolve_account_network",
        lambda _account_id: {
            "mode": "unbound_direct",
            "proxy": None,
            "disable_proxy": True,
        },
    )
    task_data = {
        "platform": 6,
        "account_id": "tiktok-a",
        "cookie_file": "account.json",
        "video_path": str(video_path),
        "title": "标题",
        "description": "正文",
        "tags": ["标签"],
    }
    return service, task_data


def test_tiktok_metadata_keeps_description_and_tags_separate():
    tags = ["#已有井号", *[f"标签{i}" for i in range(1, 11)]]

    formatted = PlatformMetadataAdapter.format(
        6,
        title="独立标题",
        description="  独立文案  ",
        tags=tags,
    )

    assert formatted == {
        "title": "独立标题",
        "description": "独立文案",
        "tags": tags[:10],
    }
    assert "#已有井号" not in formatted["description"]


def test_tiktok_uploader_passes_tags_separately(monkeypatch):
    captured = {}

    class FakeTiktokVideo:
        def __init__(
            self,
            title,
            file_path,
            tags,
            publish_date,
            account_file,
            thumbnail_path=None,
            **kwargs,
        ):
            captured.update(
                {
                    "title": title,
                    "file_path": file_path,
                    "tags": tags,
                    "publish_date": publish_date,
                    "account_file": account_file,
                    "thumbnail_path": thumbnail_path,
                    **kwargs,
                }
            )

        async def main(self):
            return {"success": True, "fingerprint_status": "stable"}

    fake_module = SimpleNamespace(TiktokVideo=FakeTiktokVideo)
    monkeypatch.setitem(sys.modules, "uploader.tk_uploader.main_chrome", fake_module)
    monkeypatch.setattr(tiktok_upload_module, "resolve_cookie_file", lambda path: path)
    monkeypatch.setattr(tiktok_upload_module, "resolve_video_file", lambda path: path)

    result = asyncio.run(
        tiktok_upload_module.TikTokUpload().upload(
            account_file="account.json",
            title="独立标题\n不应进入标题的旧内容",
            description="独立文案",
            file_path="video.mp4",
            tags=["#标签一", "标签二"],
            proxy={"server": "socks5://127.0.0.1:20000"},
            account_id="tiktok-a",
            user_id="tiktok-user-a",
        )
    )

    assert result["success"] is True
    assert result["fingerprint_status"] == "stable"
    assert captured["title"] == "独立标题\n独立文案"
    assert captured["tags"] == ["标签一", "标签二"]
    assert "#标签一" not in captured["title"]
    assert captured["proxy"] == {"server": "socks5://127.0.0.1:20000"}
    assert captured["account_id"] == "tiktok-a"
    assert captured["user_id"] == "tiktok-user-a"


def test_tiktok_uploader_passes_photo_music_separately(monkeypatch, tmp_path):
    captured = {}
    image = tmp_path / "photo.png"
    image.write_bytes(b"png")

    class FakeTiktokVideo:
        def __init__(self, title, file_path, tags, publish_date, account_file, **kwargs):
            captured.update({"title": title, "file_path": file_path, "tags": tags, **kwargs})

        async def main(self):
            return {"success": True, "content_type": "image", "music": captured.get("music")}

    monkeypatch.setitem(sys.modules, "uploader.tk_uploader.main_chrome", SimpleNamespace(TiktokVideo=FakeTiktokVideo))
    monkeypatch.setattr(tiktok_upload_module, "resolve_cookie_file", lambda path: path)
    monkeypatch.setattr(tiktok_upload_module, "resolve_video_file", lambda path: str(path))

    result = asyncio.run(
        tiktok_upload_module.TikTokUpload().upload(
            account_file="account.json",
            title="图文标题",
            description="详细描述",
            file_path=str(image),
            image_paths=[str(image)],
            content_type="image",
            tags=[],
            music={
                "music_id": "123",
                "music_name": "Test sound",
                "music_author": "Author",
                "duration": 12,
                "source": "recommend",
            },
        )
    )

    assert result["success"] is True
    assert captured["title"] == "图文标题"
    assert captured["description"] == "详细描述"
    assert captured["content_type"] == "image"
    assert captured["image_paths"] == [str(image)]
    assert captured["music"]["music_id"] == "123"


def test_publish_rejects_missing_uploader_result(monkeypatch, tmp_path):
    service, task_data = _prepare_publish_service(monkeypatch, tmp_path, None)

    with pytest.raises(RuntimeError, match="未返回发布结果"):
        asyncio.run(service.handle_single_publish(task_data))


def test_publish_rejects_non_mapping_uploader_result(monkeypatch, tmp_path):
    service, task_data = _prepare_publish_service(monkeypatch, tmp_path, True)

    with pytest.raises(RuntimeError, match="不支持的结果类型"):
        asyncio.run(service.handle_single_publish(task_data))


def test_publish_accepts_only_explicit_success(monkeypatch, tmp_path):
    service, task_data = _prepare_publish_service(
        monkeypatch,
        tmp_path,
        {"success": True, "video_id": "published-video"},
    )

    result = asyncio.run(service.handle_single_publish(task_data))

    assert result["success"] is True
    assert result["video_id"] == "published-video"


@pytest.mark.parametrize(
    ("raw_status", "expected"),
    [
        ("error", "failed"),
        ("FAIL", "failed"),
        ("done", "success"),
        ("published", "success"),
        ("canceled", "cancelled"),
        ("running", "running"),
    ],
)
def test_task_status_normalization(raw_status, expected):
    tasks_router = importlib.import_module("fastapi_app.api.v1.tasks.router")

    assert tasks_router._normalize_task_status(raw_status) == expected


def test_failed_history_task_can_be_retried(monkeypatch):
    tasks_router = importlib.import_module("fastapi_app.api.v1.tasks.router")
    publish_tasks = importlib.import_module("fastapi_app.tasks.publish_tasks")
    task_state_module = importlib.import_module("fastapi_app.tasks.task_state_manager")
    captured = {}

    monkeypatch.setattr(
        tasks_router,
        "_get_publish_task_history",
        lambda _task_id: {
            "status": "failed",
            "data": {"platform": 6, "account_id": "tiktok-a", "file_id": 101},
            "priority": 7,
        },
    )

    def fake_apply_async(**kwargs):
        captured["apply_async"] = kwargs
        return SimpleNamespace(id="new-task-id")

    def fake_create_task(**kwargs):
        captured["create_task"] = kwargs

    monkeypatch.setattr(publish_tasks.publish_single_task, "apply_async", fake_apply_async)
    monkeypatch.setattr(task_state_module.task_state_manager, "create_task", fake_create_task)

    result = tasks_router._retry_task_from_history("old-task-id")

    assert result["new_task_id"] == "new-task-id"
    assert result["source"] == "history"
    assert captured["apply_async"]["priority"] == 7
    assert captured["create_task"]["data"]["file_id"] == 101


def test_successful_history_task_cannot_be_retried(monkeypatch):
    tasks_router = importlib.import_module("fastapi_app.api.v1.tasks.router")
    monkeypatch.setattr(
        tasks_router,
        "_get_publish_task_history",
        lambda _task_id: {
            "status": "success",
            "data": {"platform": 6, "account_id": "tiktok-a", "file_id": 101},
            "priority": 5,
        },
    )

    with pytest.raises(HTTPException) as exc_info:
        tasks_router._retry_task_from_history("published-task-id")

    assert exc_info.value.status_code == 400


def test_clear_publish_history_by_status_removes_only_matching_rows(monkeypatch, tmp_path):
    tasks_router = importlib.import_module("fastapi_app.api.v1.tasks.router")
    db_runtime = importlib.import_module("fastapi_app.db.runtime")
    db_session = importlib.import_module("fastapi_app.db.session")
    db_path = tmp_path / "tasks.db"

    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE publish_tasks (task_id TEXT, status TEXT)")
        conn.executemany(
            "INSERT INTO publish_tasks (task_id, status) VALUES (?, ?)",
            [
                ("success", "success"),
                ("published", "published"),
                ("failed", "failed"),
                ("error", "error"),
                ("running", "running"),
            ],
        )

    class TestPool:
        @contextmanager
        def get_connection(self):
            conn = sqlite3.connect(db_path)
            try:
                yield conn
            finally:
                conn.close()

    monkeypatch.setattr(db_runtime, "mysql_enabled", lambda: False)
    monkeypatch.setattr(db_session, "main_db_pool", TestPool())

    assert tasks_router._clear_publish_history_by_status(["success"]) == 2
    assert tasks_router._clear_publish_history_by_status(["failed"]) == 2

    with sqlite3.connect(db_path) as conn:
        remaining = conn.execute(
            "SELECT task_id, status FROM publish_tasks ORDER BY task_id"
        ).fetchall()

    assert remaining == [("running", "running")]


def test_collection_schedule_is_isolated_from_global_schedule():
    scheduler = UserInfoSyncScheduler()
    global_schedule = importlib.import_module("schedule")
    global_job_count = len(global_schedule.get_jobs())

    scheduler.setup_collection_schedules()

    assert len(scheduler.collection_scheduler.get_jobs("analytics-collection-sync")) == 7
    assert scheduler.account_scheduler.get_jobs() == []
    assert len(global_schedule.get_jobs()) == global_job_count


def test_empty_analytics_database_triggers_initial_collection(monkeypatch):
    scheduler = UserInfoSyncScheduler()
    scheduler.collection_scheduler_running = True
    collected = []

    monkeypatch.setattr(scheduler, "_analytics_database_empty", lambda: True)
    monkeypatch.setattr(scheduler, "collect_platform_videos", collected.append)

    assert scheduler._collect_initial_data_if_empty() is True
    assert collected == [
        "douyin",
        "bilibili",
        "xiaohongshu",
        "kuaishou",
        "channels",
        "tiktok",
        "instagram",
    ]


def test_existing_analytics_data_skips_initial_collection(monkeypatch):
    scheduler = UserInfoSyncScheduler()
    scheduler.collection_scheduler_running = True
    collected = []

    monkeypatch.setattr(scheduler, "_analytics_database_empty", lambda: False)
    monkeypatch.setattr(scheduler, "collect_platform_videos", collected.append)

    assert scheduler._collect_initial_data_if_empty() is False
    assert collected == []
