from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
import glob
import os
import sys
from functools import lru_cache


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _add_candidate(candidates: list[str], value: str | Path | None) -> None:
    if not value:
        return
    path = Path(value).expanduser()
    if not path.exists() or not path.is_file():
        return
    normalized = str(path.resolve())
    if normalized.lower() not in {item.lower() for item in candidates}:
        candidates.append(normalized)


def _ffmpeg_candidates() -> list[str]:
    candidates: list[str] = []

    # The desktop supervisor may point these variables at Playwright's small
    # transport-only FFmpeg build. Keep it as a candidate, but do not stop
    # searching until we find a build that can decode normal uploaded videos.
    _add_candidate(candidates, os.getenv("LOCAL_FFMPEG_PATH"))
    _add_candidate(candidates, os.getenv("IMAGEIO_FFMPEG_EXE"))

    executable = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    for entry in os.getenv("PATH", "").split(os.pathsep):
        directory = entry.strip().strip('"')
        if directory:
            _add_candidate(candidates, Path(directory) / executable)

    # imageio-ffmpeg is used by the source environment and provides a full
    # decoder build. Discover it without importing the package so an injected
    # IMAGEIO_FFMPEG_EXE cannot redirect us back to the Playwright binary.
    for entry in sys.path:
        if not entry:
            continue
        binary_dir = Path(entry) / "imageio_ffmpeg" / "binaries"
        if binary_dir.exists():
            for match in sorted(binary_dir.glob("ffmpeg*"), reverse=True):
                _add_candidate(candidates, match)

    root = _repo_root()
    candidate_roots = [
        Path(os.getenv("PLAYWRIGHT_BROWSERS_PATH", "")),
        root / ".playwright-browsers",
        root.parent / "browsers",
    ]
    for bundled in [p for p in candidate_roots if str(p) and p.exists()]:
        if sys.platform == "win32":
            patterns = [
                str(bundled / "ffmpeg-*" / "ffmpeg.exe"),
                str(bundled / "ffmpeg-*" / "ffmpeg-win64.exe"),
                str(bundled / "ffmpeg-*" / "ffmpeg-win64" / "ffmpeg.exe"),
            ]
        else:
            patterns = [
                str(bundled / "ffmpeg-*" / "ffmpeg"),
                str(bundled / "ffmpeg-*" / "ffmpeg-linux" / "ffmpeg"),
                str(bundled / "ffmpeg-*" / "ffmpeg-mac" / "ffmpeg"),
            ]
        for p in patterns:
            matches = sorted(glob.glob(p))
            if matches:
                _add_candidate(candidates, matches[-1])

    _add_candidate(candidates, shutil.which("ffmpeg"))
    return candidates


@lru_cache(maxsize=16)
def _supports_common_video(ffmpeg: str) -> bool:
    """Return whether this FFmpeg build can decode ordinary H.264 uploads."""
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-decoders"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        output = f"{proc.stdout}\n{proc.stderr}".lower()
        return proc.returncode == 0 and " h264 " in output
    except Exception:
        return False


def find_ffmpeg() -> str | None:
    """Prefer a full FFmpeg build, with bundled transport builds as fallback."""
    candidates = _ffmpeg_candidates()
    for candidate in candidates:
        if _supports_common_video(candidate):
            return candidate

    return candidates[0] if candidates else None


def extract_first_frame(video_path: str, out_path: str, *, overwrite: bool = True) -> None:
    """
    Extract the first representative frame from a video as a PNG.
    Uses ffmpeg (bundled if available).
    """
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found (bundled Playwright ffmpeg missing and ffmpeg not on PATH)")

    src = Path(video_path)
    dst = Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() and not overwrite:
        return

    # -ss 0.1 to avoid black first frame in some codecs
    cmd = [
        ffmpeg,
        "-y" if overwrite else "-n",
        "-ss",
        "0.1",
        "-i",
        str(src),
        "-frames:v",
        "1",
        "-vf",
        "scale=iw:ih",
        str(dst),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if proc.returncode != 0 or not dst.exists():
        stderr = (proc.stderr or "").strip()
        raise RuntimeError(f"ffmpeg extract_first_frame failed: {stderr[:4000]}")

