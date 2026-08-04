from utils import video_frames


def test_find_ffmpeg_skips_transport_only_build(monkeypatch):
    monkeypatch.setattr(
        video_frames,
        "_ffmpeg_candidates",
        lambda: ["playwright-ffmpeg.exe", "full-ffmpeg.exe"],
    )
    monkeypatch.setattr(
        video_frames,
        "_supports_common_video",
        lambda path: path == "full-ffmpeg.exe",
    )

    assert video_frames.find_ffmpeg() == "full-ffmpeg.exe"


def test_find_ffmpeg_keeps_first_candidate_as_last_resort(monkeypatch):
    monkeypatch.setattr(
        video_frames,
        "_ffmpeg_candidates",
        lambda: ["playwright-ffmpeg.exe"],
    )
    monkeypatch.setattr(video_frames, "_supports_common_video", lambda _path: False)

    assert video_frames.find_ffmpeg() == "playwright-ffmpeg.exe"
