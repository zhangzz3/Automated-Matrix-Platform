import asyncio

from fastapi_app.api.v1.publish.assignment_strategies import AssignmentConfig, AssignmentEngine
from myUtils import batch_publish_service as batch_publish_module
from myUtils.batch_publish_service import BatchPublishService


def test_all_assignment_strategies_create_expected_image_tasks():
    file_ids = [101, 102]
    accounts = [
        {"account_id": "douyin-a", "platform_code": 3},
        {"account_id": "douyin-b", "platform_code": 3},
        {"account_id": "kuaishou-a", "platform_code": 4},
    ]

    all_per_account = AssignmentEngine.calculate_tasks(
        file_ids, accounts, AssignmentConfig(strategy="all_per_account")
    )
    one_per_account = AssignmentEngine.calculate_tasks(
        file_ids,
        accounts,
        AssignmentConfig(strategy="one_per_account", one_per_account_mode="sequential"),
    )
    cross_platform_all = AssignmentEngine.calculate_tasks(
        file_ids, accounts, AssignmentConfig(strategy="cross_platform_all")
    )
    per_platform_custom = AssignmentEngine.calculate_tasks(
        [101],
        accounts,
        AssignmentConfig(
            strategy="per_platform_custom",
            per_platform_overrides={3: "one_per_account", 4: "all_per_account"},
        ),
    )

    assert len(all_per_account) == 6
    assert len(one_per_account) == 3
    assert len(cross_platform_all) == 6
    assert len(per_platform_custom) == 3
    assert {task.account_id for task in per_platform_custom} == {
        "douyin-a",
        "douyin-b",
        "kuaishou-a",
    }


def test_image_publish_forwards_schedule_and_all_paths(monkeypatch, tmp_path):
    image_paths = [tmp_path / "first.png", tmp_path / "second.png"]
    for path in image_paths:
        path.write_bytes(b"image")

    captured = {}

    class FakeUploader:
        async def upload(self, **kwargs):
            captured.update(kwargs)
            return {"success": True}

    monkeypatch.setattr(batch_publish_module, "get_uploader_by_platform_code", lambda _platform: FakeUploader())
    monkeypatch.setattr(batch_publish_module, "resolve_cookie_file", lambda path: path)
    monkeypatch.setattr(batch_publish_module, "resolve_video_file", lambda path: str(path))
    monkeypatch.setattr(batch_publish_module.cookie_manager, "get_account_by_id", lambda _account_id: {})
    monkeypatch.setattr(batch_publish_module.cookie_manager, "update_account", lambda *args, **kwargs: None)

    service = BatchPublishService()
    monkeypatch.setattr(service, "_resolve_account_proxy", lambda _account_id: None)

    scheduled_time = "2026-08-04 15:30"
    result = asyncio.run(
        service.handle_single_publish(
            {
                "platform": 3,
                "account_id": "douyin-a",
                "cookie_file": "account.json",
                "file_id": 101,
                "title": "图文定时发布",
                "tags": ["测试"],
                "publish_date": scheduled_time,
                "content_type": "image",
                "image_paths": [str(path) for path in image_paths],
                "music": {"music_id": "selected-id", "music_name": "原声",
                          "music_author": "作者", "source": "fav", "category_id": "1", "duration": 28},
            }
        )
    )

    assert result["success"] is True
    assert captured["content_type"] == "image"
    assert captured["publish_date"] == scheduled_time
    assert captured["image_paths"] == [str(path) for path in image_paths]
    assert captured["file_path"] == str(image_paths[0])
    assert captured["music"] == {"music_id": "selected-id", "music_name": "原声",
                                 "music_author": "作者", "source": "fav", "category_id": "1", "duration": 28}
