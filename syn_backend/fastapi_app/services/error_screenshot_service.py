from __future__ import annotations

import base64
from pathlib import Path
from urllib.parse import unquote

MAX_SCREENSHOT_BYTES = 12 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class ErrorScreenshotError(Exception):
    status_code = 400


class ScreenshotForbidden(ErrorScreenshotError):
    status_code = 403


class ScreenshotNotFound(ErrorScreenshotError):
    status_code = 404


class ScreenshotTooLarge(ErrorScreenshotError):
    status_code = 413


def _resolve_candidate(raw_path: str, error_dir: Path) -> Path:
    try:
        root = Path(error_dir).resolve()
        candidate = Path(unquote(str(raw_path))).resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        raise ScreenshotForbidden("截图路径不合法") from exc
    if candidate == root or root not in candidate.parents:
        raise ScreenshotForbidden("截图路径不合法")
    return candidate


def load_error_screenshot(
    raw_path: str,
    error_dir: Path,
    *,
    max_bytes: int = MAX_SCREENSHOT_BYTES,
) -> dict[str, str]:
    """Read a PNG error screenshot stored under ``error_dir`` only.

    The path comes from task/result rows, so it is treated as untrusted input:
    resolve symlinks, require the result to stay inside the module's screenshot
    directory, require a real PNG (suffix + signature) and enforce the size
    limit. All filesystem errors are mapped to controlled HTTP statuses.
    """
    if not raw_path or not str(raw_path).strip():
        raise ScreenshotNotFound("截图不存在或已被清理")
    candidate = _resolve_candidate(raw_path, error_dir)
    if candidate.suffix.lower() != ".png":
        raise ScreenshotNotFound("仅支持 PNG 截图")
    try:
        if not candidate.is_file():
            raise ScreenshotNotFound("截图不存在或已被清理")
        size = candidate.stat().st_size
    except (OSError, ValueError, RuntimeError) as exc:
        raise ScreenshotNotFound("截图不存在或已被清理") from exc
    if size > max_bytes:
        raise ScreenshotTooLarge("截图文件过大")
    try:
        with candidate.open("rb") as handle:
            signature = handle.read(len(PNG_SIGNATURE))
            if signature != PNG_SIGNATURE:
                raise ScreenshotNotFound("仅支持 PNG 截图")
            handle.seek(0)
            payload = handle.read()
    except (OSError, ValueError, RuntimeError) as exc:
        if isinstance(exc, ScreenshotNotFound):
            raise
        raise ScreenshotNotFound("截图不存在或已被清理") from exc
    encoded = base64.b64encode(payload).decode("ascii")
    return {
        "name": candidate.name,
        "content_type": "image/png",
        "data_url": f"data:image/png;base64,{encoded}",
    }
