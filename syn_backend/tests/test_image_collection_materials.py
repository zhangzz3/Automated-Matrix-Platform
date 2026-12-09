import asyncio
import io
import sqlite3

from fastapi import UploadFile

from fastapi_app.api.v1.files.router import upload_and_save
from fastapi_app.api.v1.files.services import FileService
from fastapi_app.core.config import settings
from fastapi_app.db.schema import ensure_main_db_schema


def test_image_collection_is_listed_and_deleted_as_one_material(tmp_path):
    video_dir = tmp_path / "videoFile"
    video_dir.mkdir()
    image_names = ["first.png", "second.png"]
    for name in image_names:
        (video_dir / name).write_bytes(b"image-data")

    db_path = tmp_path / "database.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    ensure_main_db_schema(conn)

    service = FileService()
    service.video_dir = video_dir
    service.covers_dir = video_dir / "covers"
    service.covers_dir.mkdir()

    async def run_test():
        file_id = await service.save_file_record(
            conn,
            filename="图片合集",
            file_path=image_names[0],
            filesize_mb=0.01,
            media_type="image",
            image_paths=image_names,
            collection_count=2,
            cover_image=image_names[0],
        )

        listed = await service.list_files(conn)
        material = listed.items[0]
        assert material.media_type == "image"
        assert material.image_paths == image_names
        assert material.collection_count == 2

        assert await service.delete_file(conn, file_id)
        assert all(not (video_dir / name).exists() for name in image_names)

    try:
        asyncio.run(run_test())
    finally:
        conn.close()


def test_upload_and_save_sets_image_media_type(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "VIDEO_FILES_DIR", str(tmp_path))

    class StubService:
        def validate_disk_space(self, _filesize_mb):
            return True

        async def save_file_record(self, _db, **kwargs):
            assert kwargs["media_type"] == "image"
            assert kwargs["collection_count"] == 1
            assert len(kwargs["image_paths"]) == 1
            return 7

    upload = UploadFile(filename="cover.png", file=io.BytesIO(b"image-data"))

    response = asyncio.run(
        upload_and_save(
            file=upload,
            filename=None,
            note=None,
            group=None,
            db=object(),
            service=StubService(),
        )
    )

    assert response.success is True
    assert response.data["id"] == 7
