import asyncio

from platforms.kuaishou.music import normalize_music_target
from platforms.kuaishou.upload import KuaishouUpload


def test_normalize_kuaishou_music_requires_name_and_trims_metadata():
    assert normalize_music_target({
        "music_name": "  测试歌曲  ",
        "music_author": "  测试作者 ",
        "music_id": "ignored-by-kuaishou-editor",
    }) == {
        "music_name": "测试歌曲",
        "music_author": "测试作者",
        "source": "kuaishou",
    }


def test_normalize_kuaishou_music_rejects_empty_name():
    try:
        normalize_music_target({"music_name": "  "})
    except ValueError as exc:
        assert "音乐名称" in str(exc)
    else:
        raise AssertionError("empty Kuaishou music name must be rejected")


def test_kuaishou_image_upload_forwards_music(monkeypatch, tmp_path):
    image = tmp_path / "image.png"
    image.write_bytes(b"image")
    captured = {}

    class FakeUploader:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)

        async def main(self):
            return None

    monkeypatch.setattr("uploader.ks_uploader.main.KSVideo", FakeUploader)
    monkeypatch.setattr(
        "platforms.kuaishou.upload.resolve_cookie_file", lambda value: value
    )
    monkeypatch.setattr(
        "platforms.kuaishou.upload.resolve_video_file",
        lambda value: str(value),
    )

    asyncio.run(KuaishouUpload().upload(
        account_file="account.json",
        title="图文",
        file_path=str(image),
        tags=[],
        content_type="image",
        image_paths=[str(image)],
        music={
            "music_name": "测试歌曲",
            "music_author": "作者",
            "source": "kuaishou",
        },
    ))

    assert captured["music"] == {
        "music_name": "测试歌曲",
        "music_author": "作者",
        "source": "kuaishou",
    }
