from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from reserved_features.comment_image_reply import CommentReplyMessage


DOUYIN_COMMENT_MAX_IMAGES = 1
DOUYIN_COMMENT_MAX_IMAGE_BYTES = 10 * 1024 * 1024


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return [value]
        return parsed if isinstance(parsed, list) else [parsed]
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def decode_comment_templates(value: Any) -> list[dict[str, Any]]:
    """Read both legacy string templates and image-aware template objects."""
    templates: list[dict[str, Any]] = []
    for raw in _as_list(value):
        if isinstance(raw, Mapping):
            text = str(raw.get("text") or "").strip()
            raw_images = raw.get("image_paths") or []
            image_paths = [
                str(path).strip()
                for path in _as_list(raw_images)
                if str(path or "").strip()
            ]
        else:
            text = str(raw or "").strip()
            image_paths = []
        if text:
            templates.append({"text": text, "image_paths": image_paths})
    return templates


def prepare_douyin_comment_message(
    text: Any,
    image_paths: Any = None,
) -> dict[str, Any]:
    paths = [
        str(path).strip()
        for path in _as_list(image_paths)
        if str(path or "").strip()
    ]
    prepared = CommentReplyMessage(text=str(text or ""), image_paths=paths).prepare(
        max_images=DOUYIN_COMMENT_MAX_IMAGES
    )
    for image_path in prepared["image_paths"]:
        if Path(image_path).stat().st_size > DOUYIN_COMMENT_MAX_IMAGE_BYTES:
            raise ValueError("评论图片不能超过10MB")
    return prepared


def normalize_comment_templates(
    values: Iterable[Any],
    *,
    max_templates: int,
    max_text_length: int,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, tuple[str, ...]]] = set()
    for raw in _as_list(values):
        if isinstance(raw, Mapping):
            text = raw.get("text")
            image_paths = raw.get("image_paths")
        else:
            text = raw
            image_paths = None
        prepared = prepare_douyin_comment_message(text, image_paths)
        if len(prepared["text"]) > max_text_length:
            raise ValueError(f"单条评论不能超过{max_text_length}个字符")
        key = (prepared["text"], tuple(prepared["image_paths"]))
        if key in seen:
            continue
        seen.add(key)
        normalized.append(prepared)
    if not normalized:
        raise ValueError("至少需要一条引流评论文案")
    if len(normalized) > max_templates:
        raise ValueError(f"引流评论文案最多支持{max_templates}条")
    return normalized
