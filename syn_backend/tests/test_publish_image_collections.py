import json

from fastapi_app.api.v1.publish.services import PublishService


def test_image_collection_keeps_all_paths_for_one_record(monkeypatch):
    service = PublishService.__new__(PublishService)
    monkeypatch.setattr(service, "_portable_video_path", lambda path: f"resolved/{path}")

    paths = service._image_paths_for_record(
        {
            "file_path": "first.png",
            "image_paths": json.dumps(["first.png", "second.png"], ensure_ascii=False),
        }
    )

    assert paths == ["resolved/first.png", "resolved/second.png"]


def test_single_image_record_falls_back_to_file_path(monkeypatch):
    service = PublishService.__new__(PublishService)
    monkeypatch.setattr(service, "_portable_video_path", lambda path: path)

    assert service._image_paths_for_record({"file_path": "only.png", "image_paths": None}) == ["only.png"]
