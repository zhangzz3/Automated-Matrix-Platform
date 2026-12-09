"""Platform-independent contract reserved for future image comment replies."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence


class ReplyContentType(str, Enum):
    TEXT = "text"
    IMAGE_TEXT = "image_text"


class ReplyValidationError(ValueError):
    """Raised when reserved reply content cannot be prepared safely."""


@dataclass(frozen=True)
class CommentReplyTarget:
    platform: str
    account_id: str
    comment_id: str
    video_id: str | None = None


@dataclass(frozen=True)
class CommentReplyResult:
    success: bool
    message: str = ""
    platform_reply_id: str | None = None
    raw: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class CommentReplyMessage:
    text: str
    image_paths: Sequence[str | Path] = ()

    DEFAULT_MAX_IMAGES = 9
    SUPPORTED_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})

    @property
    def content_type(self) -> ReplyContentType:
        return ReplyContentType.IMAGE_TEXT if self.image_paths else ReplyContentType.TEXT

    def prepare(self, *, max_images: int = DEFAULT_MAX_IMAGES) -> dict[str, Any]:
        normalized_text = self.text.strip()
        if not normalized_text:
            if self.image_paths:
                raise ReplyValidationError("image replies must include reply text")
            raise ReplyValidationError("reply text cannot be empty")

        if max_images < 1:
            raise ReplyValidationError("max_images must be at least 1")
        if len(self.image_paths) > max_images:
            raise ReplyValidationError(
                f"image count {len(self.image_paths)} exceeds limit {max_images}"
            )

        normalized_images: list[str] = []
        for raw_path in self.image_paths:
            image_path = Path(raw_path).expanduser().resolve()
            if image_path.suffix.lower() not in self.SUPPORTED_IMAGE_SUFFIXES:
                raise ReplyValidationError(
                    f"unsupported image type: {image_path.suffix or '<none>'}"
                )
            if not image_path.is_file():
                raise ReplyValidationError(f"image file does not exist: {image_path}")
            normalized_images.append(str(image_path))

        return {
            "content_type": self.content_type.value,
            "text": normalized_text,
            "image_paths": normalized_images,
        }


class CommentReplyAdapter(Protocol):
    async def send_reply(
        self,
        target: CommentReplyTarget,
        message: CommentReplyMessage,
    ) -> CommentReplyResult:
        """Send a prepared reply through a future platform-specific adapter."""
