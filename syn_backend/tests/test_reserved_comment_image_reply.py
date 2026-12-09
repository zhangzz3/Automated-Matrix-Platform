from pathlib import Path

import pytest

from reserved_features.comment_image_reply import (
    CommentReplyAdapter,
    CommentReplyMessage,
    CommentReplyResult,
    CommentReplyTarget,
    ReplyContentType,
    ReplyValidationError,
)


def test_prepares_text_only_reply() -> None:
    message = CommentReplyMessage(text="  thanks for your comment  ")

    assert message.content_type is ReplyContentType.TEXT
    assert message.prepare() == {
        "content_type": "text",
        "text": "thanks for your comment",
        "image_paths": [],
    }


def test_prepares_image_text_reply(tmp_path: Path) -> None:
    image = tmp_path / "reply.JPG"
    image.write_bytes(b"test-image")
    message = CommentReplyMessage(text="Here is the image", image_paths=[image])

    assert message.content_type is ReplyContentType.IMAGE_TEXT
    assert message.prepare() == {
        "content_type": "image_text",
        "text": "Here is the image",
        "image_paths": [str(image.resolve())],
    }


def test_rejects_missing_image(tmp_path: Path) -> None:
    message = CommentReplyMessage(
        text="missing image",
        image_paths=[tmp_path / "missing.png"],
    )

    with pytest.raises(ReplyValidationError, match="does not exist"):
        message.prepare()


def test_rejects_unsupported_image_type(tmp_path: Path) -> None:
    image = tmp_path / "reply.gif"
    image.write_bytes(b"gif")

    with pytest.raises(ReplyValidationError, match="unsupported image type"):
        CommentReplyMessage(text="unsupported", image_paths=[image]).prepare()


def test_rejects_image_without_text(tmp_path: Path) -> None:
    image = tmp_path / "reply.png"
    image.write_bytes(b"png")

    with pytest.raises(ReplyValidationError, match="must include reply text"):
        CommentReplyMessage(text="   ", image_paths=[image]).prepare()


def test_rejects_image_count_over_limit(tmp_path: Path) -> None:
    images = []
    for index in range(3):
        image = tmp_path / f"reply-{index}.png"
        image.write_bytes(b"png")
        images.append(image)

    with pytest.raises(ReplyValidationError, match="exceeds limit 2"):
        CommentReplyMessage(text="too many", image_paths=images).prepare(max_images=2)


@pytest.mark.asyncio
async def test_fake_adapter_can_consume_reserved_contract(tmp_path: Path) -> None:
    image = tmp_path / "reply.webp"
    image.write_bytes(b"webp")
    target = CommentReplyTarget(
        platform="test-platform",
        account_id="account-1",
        comment_id="comment-1",
        video_id="video-1",
    )
    message = CommentReplyMessage(text="fake send", image_paths=[image])

    class FakeAdapter:
        async def send_reply(
            self,
            received_target: CommentReplyTarget,
            received_message: CommentReplyMessage,
        ) -> CommentReplyResult:
            assert received_target == target
            assert received_message.prepare()["content_type"] == "image_text"
            return CommentReplyResult(success=True, platform_reply_id="fake-reply-1")

    adapter: CommentReplyAdapter = FakeAdapter()
    result = await adapter.send_reply(target, message)

    assert result.success is True
    assert result.platform_reply_id == "fake-reply-1"
