"""从 imapi 的 protobuf 响应里解析「精确未读」。

思路（实测数据验证）：
- 消息：每条消息是 protobuf 子消息，含
    f1 = 会话ID（字符串）
    f3 = 消息ID（varint）
    f4 = 时间戳（微秒）
    f7 = 发送者 uid
- 已读位置：readindex 响应里
    f6 -> f<命令号> -> f1[重复] -> { f1: 会话ID, f3[重复]: { f1: uid, f3: 已读时间戳 } }

未读 = 对方发来的、时间戳 > 我的已读时间戳 的消息条数。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple


def _varint(buf: bytes, index: int) -> Tuple[int, int]:
    value = 0
    shift = 0
    for _ in range(10):
        if index >= len(buf):
            raise ValueError("truncated varint")
        byte = buf[index]
        index += 1
        if shift == 63 and byte > 1:
            raise ValueError("varint overflow")
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, index
        shift += 7
    raise ValueError("varint overflow")


def iter_fields(buf: bytes) -> Iterable[Tuple[int, int, Any]]:
    """遍历 protobuf 字段：(field_no, wire_type, value)。wire2 返回 bytes。"""
    index = 0
    while index < len(buf):
        tag, index = _varint(buf, index)
        field_no, wire = tag >> 3, tag & 7
        if field_no == 0:
            raise ValueError("invalid field number")
        if wire == 0:
            value, index = _varint(buf, index)
            yield field_no, wire, value
        elif wire == 2:
            length, index = _varint(buf, index)
            if length > len(buf) - index:
                raise ValueError("truncated bytes field")
            chunk = buf[index:index + length]
            index += length
            yield field_no, wire, chunk
        elif wire == 5:
            if len(buf) - index < 4:
                raise ValueError("truncated fixed32")
            yield field_no, wire, buf[index:index + 4]
            index += 4
        elif wire == 1:
            if len(buf) - index < 8:
                raise ValueError("truncated fixed64")
            yield field_no, wire, buf[index:index + 8]
            index += 8
        else:
            raise ValueError("unsupported wire type")


def _text(chunk: bytes) -> Optional[str]:
    if chunk and all(32 <= c < 127 for c in chunk):
        return chunk.decode("utf-8", "ignore")
    return None


def _nested_fields(value: bytes) -> List[Tuple[int, int, Any]]:
    # A length-delimited field may contain text or opaque bytes, not a message.
    try:
        return list(iter_fields(value))
    except ValueError:
        return []


def extract_messages(body: bytes, max_depth: int = 8) -> List[Dict[str, Any]]:
    """递归找出所有「消息」子消息（含 f1 字符串 + f3/f4/f7 varint）。"""
    found: List[Dict[str, Any]] = []

    def walk(buf: bytes, depth: int) -> None:
        if depth > max_depth:
            return
        for field_no, wire, value in iter_fields(buf):
            if wire != 2 or not isinstance(value, bytes):
                continue
            kids = _nested_fields(value)
            if not kids:
                continue
            payload = {f: v for f, w, v in kids if w == 0}
            texts = {f: _text(v) for f, w, v in kids if w == 2}
            conv_id = texts.get(1)
            if (
                isinstance(conv_id, str)
                and conv_id
                and 3 in payload
                and 4 in payload
                and 7 in payload
            ):
                found.append(
                    {
                        "conversation_id": conv_id,
                        "message_id": payload.get(3),
                        "timestamp": payload.get(4),
                        "sender_uid": payload.get(7),
                    }
                )
                continue
            walk(value, depth + 1)

    walk(body, 0)
    return found


def extract_read_indexes(body: bytes, max_depth: int = 8) -> Dict[str, Dict[int, int]]:
    """递归找出已读位置：{会话ID: {uid: 已读时间戳}}。"""
    result: Dict[str, Dict[int, int]] = {}

    def walk(buf: bytes, depth: int) -> None:
        if depth > max_depth:
            return
        for field_no, wire, value in iter_fields(buf):
            if wire != 2 or not isinstance(value, bytes):
                continue
            kids = _nested_fields(value)
            if not kids:
                continue
            texts = {f: _text(v) for f, w, v in kids if w == 2}
            conv_id = texts.get(1)
            entries = [v for f, w, v in kids if f == 3 and w == 2]
            if isinstance(conv_id, str) and conv_id and entries:
                per_user: Dict[int, int] = {}
                for entry in entries:
                    scalars = {f: v for f, w, v in _nested_fields(entry) if w == 0}
                    if 1 in scalars and 3 in scalars:
                        per_user[int(scalars[1])] = int(scalars[3])
                if per_user:
                    result.setdefault(conv_id, {}).update(per_user)
                    continue
            walk(value, depth + 1)

    walk(body, 0)
    return result


def my_uid_from_conversation_id(conversation_id: str) -> Optional[int]:
    """会话ID 形如 ``0:1:<我的uid>:<对方uid>``，取第三段。"""
    parts = (conversation_id or "").split(":")
    if len(parts) >= 4 and parts[2].isdigit():
        return int(parts[2])
    return None


def compute_unread(
    messages: List[Dict[str, Any]],
    read_index: Dict[int, int],
    my_uid: Optional[int],
) -> Dict[str, int]:
    """按会话统计未读条数：对方发来的、晚于我的已读时间戳的消息。"""
    unread: Dict[str, int] = {}
    for message in messages:
        conv_id = str(message.get("conversation_id") or "")
        sender = message.get("sender_uid")
        ts = message.get("timestamp")
        if not conv_id or sender is None or ts is None:
            continue
        if my_uid is not None and int(sender) == int(my_uid):
            continue
        my_read_ts = read_index.get(int(my_uid)) if my_uid is not None else None
        if my_read_ts is not None and int(ts) <= int(my_read_ts):
            continue
        unread[conv_id] = unread.get(conv_id, 0) + 1
    return unread
