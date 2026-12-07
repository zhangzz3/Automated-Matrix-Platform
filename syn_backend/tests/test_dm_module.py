"""私信模块测试：结果四态、平台提示分类、持久化往返。

这些测试不依赖网络与真实账号，只验证纯逻辑与 SQLite 读写。
"""

import os
import sys
import tempfile
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from myUtils.dm_result import DmReason, DmResult, DmStatus, classify_platform_hint  # noqa: E402


@pytest.mark.parametrize(
    "hint,expected",
    [
        ("对方设置了互相关注才能发送", DmReason.NOT_MUTUAL),
        ("请先关注对方", DmReason.FOLLOW_GATE),
        ("对方隐私设置不接收消息", DmReason.PRIVACY_BLOCKED),
        ("操作过于频繁，请稍后再试", DmReason.ACCOUNT_RESTRICTED),
        ("请完成安全验证", DmReason.NEED_VERIFICATION),
        ("用户不存在", DmReason.TARGET_GONE),
    ],
)
def test_classify_platform_hint(hint, expected):
    assert classify_platform_hint(hint) is expected


def test_classify_unknown_hint_returns_none():
    assert classify_platform_hint("") is None
    assert classify_platform_hint("今天的推荐不错") is None


def test_result_states_and_delivery_semantics():
    sent = DmResult.sent("ok")
    uncertain = DmResult.uncertain()
    blocked = DmResult.blocked(DmReason.NOT_MUTUAL)
    failed = DmResult.failed(DmReason.PAGE_ERROR)

    assert sent.status is DmStatus.SENT and sent.ok and sent.counts_as_delivered
    # 只有确认成功才算送达，uncertain 不进送达率
    assert not uncertain.ok and not uncertain.counts_as_delivered
    assert blocked.status is DmStatus.BLOCKED and not blocked.counts_as_delivered
    assert failed.status is DmStatus.FAILED


def test_from_hint_maps_to_blocked_or_failed():
    blocked = DmResult.from_hint("对方设置了隐私")
    assert blocked is not None and blocked.status is DmStatus.BLOCKED

    failed = DmResult.from_hint("用户不存在")
    assert failed is not None and failed.status is DmStatus.FAILED

    assert DmResult.from_hint("随便一句话") is None


def test_limits_daily_and_interval(monkeypatch):
    """额度：当日上限与最小间隔都应阻断发送。"""
    from fastapi_app.services import dm_limits

    monkeypatch.setattr(dm_limits, "_redis", lambda: None)
    dm_limits._memory.clear()
    dm_limits._memory_last_send.clear()
    monkeypatch.setenv("SYNAPSE_DM_DAILY_LIMIT", "2")
    monkeypatch.setenv("SYNAPSE_DM_ROUND_LIMIT", "1")
    monkeypatch.setenv("SYNAPSE_DM_MIN_INTERVAL_SECONDS", "0")

    account = "acc-limit"
    assert dm_limits.check(account) is None

    dm_limits.bump(account)
    dm_limits.bump(account)
    block = dm_limits.check(account)
    assert block is not None and block["reason"] == "daily_limit"

    # 换账号：本轮上限先触发
    other = "acc-round"
    assert dm_limits.check(other, sent_in_round=1)["reason"] == "round_limit"

    # 最小间隔
    monkeypatch.setenv("SYNAPSE_DM_DAILY_LIMIT", "20")
    monkeypatch.setenv("SYNAPSE_DM_MIN_INTERVAL_SECONDS", "60")
    monkeypatch.setattr(dm_limits, "last_send_at", lambda _a: __import__("time").time() - 1)
    block = dm_limits.check("acc-interval")
    assert block is not None and block["reason"] == "min_interval"


def test_limits_min_interval_survives_redis_failure(monkeypatch):
    from fastapi_app.services import dm_limits

    monkeypatch.setattr(dm_limits, "_redis", lambda: None)
    dm_limits._memory.clear()
    dm_limits._memory_last_send.clear()
    monkeypatch.setenv("SYNAPSE_DM_DAILY_LIMIT", "20")
    monkeypatch.setenv("SYNAPSE_DM_ROUND_LIMIT", "10")
    monkeypatch.setenv("SYNAPSE_DM_MIN_INTERVAL_SECONDS", "60")

    dm_limits.mark_send("acc-redis-down")
    block = dm_limits.check("acc-redis-down")
    assert block is not None and block["reason"] == "min_interval"


def test_unread_inference(tmp_path, monkeypatch):
    """未读推断：预览变了才算新消息，自己发出去的内容不算。"""
    db_file = tmp_path / "dm_unread.db"

    import fastapi_app.db.session as session_module

    class _Pool:
        def get_connection(self):
            import sqlite3
            from contextlib import contextmanager

            @contextmanager
            def _cm():
                conn = sqlite3.connect(str(db_file), check_same_thread=False)
                conn.row_factory = sqlite3.Row
                try:
                    yield conn
                finally:
                    conn.close()

            return _cm()

    monkeypatch.setattr(session_module, "main_db_pool", _Pool())

    from fastapi_app.services import dm_store

    monkeypatch.setattr(dm_store, "main_db_pool", session_module.main_db_pool)
    dm_store._initialized = False
    dm_store.ensure_schema(force=True)

    item = {"peer_key": "p1", "peer_nickname": "小A", "preview": "你好", "unread_count": 0}

    # 首次见到这个会话：不猜未读
    dm_store.bulk_ingest_conversations("accU", [dict(item)])
    conv = dm_store.list_conversations(account_id="accU")[0]
    assert conv["unread_count"] == 0

    # 同一预览重复扫描：仍然是 0
    dm_store.bulk_ingest_conversations("accU", [dict(item)])
    assert dm_store.list_conversations(account_id="accU")[0]["unread_count"] == 0

    # 预览变化（对方发了新消息）：标记为 1
    dm_store.bulk_ingest_conversations("accU", [{**item, "preview": "在吗"}])
    inferred = dm_store.list_conversations(account_id="accU")[0]
    assert inferred["unread_count"] == 1
    assert inferred["unread_is_inferred"] == 1

    # 预览变成我们刚发出的内容：不算未读
    dm_store.add_message(conv["id"], "accU", "p1", "out", "好的", preview_hash="h-out")
    dm_store.bulk_ingest_conversations("accU", [{**item, "preview": "好的"}])
    cleared = dm_store.list_conversations(account_id="accU")[0]
    assert cleared["unread_count"] == 0
    assert cleared["unread_is_inferred"] == 0


def test_direction_from_class():
    """方向优先读 class：isFromMe=out，contentBox=in，其它 unknown。"""
    from platforms.douyin.dm import direction_from_class

    assert direction_from_class("messageMessageBoxcontentBox messageMessageBoxisFromMe") == "out"
    assert direction_from_class("messageMessageBoxcontentBox") == "in"
    assert direction_from_class("MessageBoxContentcolumnBox") == "in"
    assert direction_from_class("") == "unknown"
    assert direction_from_class("someOtherClass") == "unknown"


def _temp_pool(tmp_path, monkeypatch, name: str):
    """把 dm_store 的主库连接池换成临时 sqlite 文件。"""
    import sqlite3
    from contextlib import contextmanager

    import fastapi_app.db.session as session_module
    from fastapi_app.services import dm_store

    db_file = tmp_path / name

    class _Pool:
        def get_connection(self):
            @contextmanager
            def _cm():
                conn = sqlite3.connect(str(db_file), check_same_thread=False)
                conn.row_factory = sqlite3.Row
                try:
                    yield conn
                finally:
                    conn.close()

            return _cm()

    monkeypatch.setattr(session_module, "main_db_pool", _Pool())
    monkeypatch.setattr(dm_store, "main_db_pool", session_module.main_db_pool)
    dm_store._initialized = False
    dm_store.ensure_schema(force=True)
    return dm_store


def test_unread_persists_until_opened(tmp_path, monkeypatch):
    """扫描不得清除未读；只有 mark_read（打开/同步/发送成功）才清零。"""
    dm_store = _temp_pool(tmp_path, monkeypatch, "dm_unread_persist.db")

    item = {"peer_key": "p1", "peer_nickname": "小A", "preview": "你好", "unread_count": 0}
    dm_store.bulk_ingest_conversations("accP", [dict(item)])
    assert dm_store.list_conversations(account_id="accP")[0]["unread_count"] == 0

    # 对方发来新消息 → 推断为 1
    dm_store.bulk_ingest_conversations("accP", [{**item, "preview": "在吗"}])
    persisted = next(
        item for item in dm_store.list_conversations(account_id="accP") if item["peer_key"] == "p1"
    )
    assert persisted["unread_count"] == 1

    # 再次扫描、预览未变化 → 未读必须保留（这就是之前的 bug）
    dm_store.bulk_ingest_conversations("accP", [{**item, "preview": "在吗"}])
    persisted = next(
        item for item in dm_store.list_conversations(account_id="accP") if item["peer_key"] == "p1"
    )
    assert persisted["unread_count"] == 1

    # 另一个会话的扫描不影响这个会话
    dm_store.bulk_ingest_conversations(
        "accP", [{"peer_key": "p2", "peer_nickname": "小B", "preview": "hi", "unread_count": 0}]
    )
    persisted = next(
        item for item in dm_store.list_conversations(account_id="accP") if item["peer_key"] == "p1"
    )
    assert persisted["unread_count"] == 1

    # 打开会话 → 清零
    conv_id = persisted["id"]
    dm_store.mark_read(conv_id)
    assert next(
        item for item in dm_store.list_conversations(account_id="accP") if item["peer_key"] == "p1"
    )["unread_count"] == 0


def test_message_dedupe_sliding_window(tmp_path, monkeypatch):
    """滑动窗口：A/B/C 之后再同步 B/C/D，只应补 D，不能重复 B/C。"""
    dm_store = _temp_pool(tmp_path, monkeypatch, "dm_sliding.db")

    conv_id = dm_store.upsert_conversation("accS", "peerS", nickname="小C")

    def message(text, direction="in"):
        return {"content": text, "direction": direction}

    dm_store.ingest_messages(conv_id, "accS", "peerS", [message("A"), message("B"), message("C")])
    stored = dm_store.list_messages(conv_id, limit=100)
    assert [m["content"] for m in stored] == ["A", "B", "C"]

    dm_store.ingest_messages(conv_id, "accS", "peerS", [message("B"), message("C"), message("D")])
    stored = dm_store.list_messages(conv_id, limit=100)
    assert [m["content"] for m in stored] == ["A", "B", "C", "D"], [m["content"] for m in stored]

    # 连续两条相同内容（对方真的发了两次）应保留两条
    dm_store.ingest_messages(conv_id, "accS", "peerS", [message("E"), message("E")])
    stored = dm_store.list_messages(conv_id, limit=100)
    assert [m["content"] for m in stored] == ["A", "B", "C", "D", "E", "E"]


def test_message_ids_allow_distinct_same_content(tmp_path, monkeypatch):
    """平台 ID 存在时，两条相同文本的不同消息必须分别保存。"""
    dm_store = _temp_pool(tmp_path, monkeypatch, "dm_message_ids.db")
    conv_id = dm_store.upsert_conversation("accID", "peerID", nickname="小D")

    def message(platform_id):
        return {"content": "同一句话", "direction": "in", "platform_message_id": platform_id}

    assert dm_store.ingest_messages(conv_id, "accID", "peerID", [message("m1")]) == 1
    assert dm_store.ingest_messages(conv_id, "accID", "peerID", [message("m1"), message("m2")]) == 1
    assert dm_store.ingest_messages(conv_id, "accID", "peerID", [message("m1"), message("m2")]) == 0
    assert [item["platform_message_id"] for item in dm_store.list_messages(conv_id, limit=10)] == ["m1", "m2"]


def test_platform_echo_reconciles_local_outgoing_message(tmp_path, monkeypatch):
    """按文本去重不等于验证了平台消息身份，不能回填发送时间。"""
    dm_store = _temp_pool(tmp_path, monkeypatch, "dm_outgoing_echo.db")
    monkeypatch.setattr(dm_store, "_now", lambda: "2099-01-01 00:00:00")
    conv_id = dm_store.upsert_conversation("accEcho", "peerEcho", nickname="小回显")

    local_id = dm_store.add_message(conv_id, "accEcho", "peerEcho", "out", "  你好  ", preview_hash="local-1")
    assert local_id is not None
    assert dm_store.ingest_messages(
        conv_id,
        "accEcho",
        "peerEcho",
        [{"content": "你好", "direction": "out", "sent_at": "2026-11-27T06:54:22+00:00"}],
    ) == 0
    rows = dm_store.list_messages(conv_id, limit=20)
    assert len(rows) == 1
    assert rows[0]["content"] == "  你好  "
    assert rows[0]["created_at"] == "2099-01-01 00:00:00"
    assert rows[0]["sent_at"] is None


def test_dm_legacy_times_remain_unknown_and_exact_match_backfills(tmp_path, monkeypatch):
    store = _temp_pool(tmp_path, monkeypatch, "dm_legacy_times.db")
    conv_id = store.upsert_conversation("account", "id:20")
    bubbles = [
        {"content": "第一条", "direction": "in", "platform_message_id": "1"},
        {"content": "第二条", "direction": "in", "platform_message_id": "2"},
        {"content": "不能靠文字回填", "direction": "in"},
    ]
    assert store.ingest_messages(conv_id, "account", "id:20", bubbles) == 3
    with store.main_db_pool.get_connection() as conn:
        conn.execute("ALTER TABLE dm_messages DROP COLUMN sent_at")
        conn.commit()
    store.ensure_schema(force=True)
    store.ensure_schema(force=True)
    before = store.list_messages(conv_id)
    assert len({row["created_at"] for row in before}) == 1
    assert all(row["sent_at"] is None for row in before)

    times = ["2026-11-27T06:54:22+00:00", "2026-11-27T07:12:53+00:00"]
    for index, bubble in enumerate(bubbles):
        bubble["sent_at"] = times[index % 2]
    assert store.ingest_messages(conv_id, "account", "id:20", bubbles) == 0
    assert store.ingest_messages(conv_id, "account", "id:20", bubbles) == 0
    after = store.list_messages(conv_id)
    assert after == [{**row, "sent_at": sent_at} for row, sent_at in zip(before, [*times, None])]


def test_dm_rehome_keeps_sent_at_for_inserted_and_existing_message(tmp_path, monkeypatch):
    store = _temp_pool(tmp_path, monkeypatch, "dm_rehome_times.db")
    old = store.upsert_conversation("old", "id:20")
    canonical = store.upsert_conversation("new", "id:20")
    when = "2026-11-27T06:54:22+00:00"
    store.add_message(old, "old", "id:20", "in", "existing", platform_message_id="1", preview_hash="same")
    store.add_message(canonical, "new", "id:20", "in", "existing", platform_message_id="1", preview_hash="same")
    store.ingest_messages(old, "old", "id:20", [
        {"content": "existing", "direction": "in", "platform_message_id": "1", "sent_at": when},
        {"content": "moved", "direction": "out", "platform_message_id": "2", "sent_at": when},
    ])
    store.rehome_account("old", "new")
    assert [(row["content"], row["sent_at"]) for row in store.list_messages(canonical)] == [
        ("existing", when), ("moved", when),
    ]


def test_preview_is_provisional_and_resolves_to_real_direction(tmp_path, monkeypatch):
    """会话列表预览不能先伪装成 incoming；同步气泡后应原地升级。"""
    dm_store = _temp_pool(tmp_path, monkeypatch, "dm_preview_resolution.db")

    item = {"peer_key": "peer-preview", "peer_nickname": "小预览", "preview": "刚发的内容", "unread_count": 0}
    dm_store.bulk_ingest_conversations("acc-preview", [item])
    conv = dm_store.list_conversations(account_id="acc-preview")[0]
    provisional = dm_store.list_messages(conv["id"], limit=20)
    assert len(provisional) == 1 and provisional[0]["direction"] == "unknown"

    assert dm_store.ingest_messages(
        conv["id"],
        "acc-preview",
        "peer-preview",
        [{"content": "刚发的内容", "direction": "out"}],
    ) == 0  # 原地升级，不新增重复气泡
    resolved = dm_store.list_messages(conv["id"], limit=20)
    assert len(resolved) == 1 and resolved[0]["direction"] == "out"


def test_scan_complete_flag_controls_cleanup(tmp_path, monkeypatch):
    """scan_complete=False 不删本地历史；=True 才允许清理未出现的会话。"""
    dm_store = _temp_pool(tmp_path, monkeypatch, "dm_scan_flag.db")

    dm_store.bulk_ingest_conversations(
        "accF",
        [
            {"peer_key": "old", "peer_nickname": "老会话", "preview": "旧", "unread_count": 0},
            {"peer_key": "keep", "peer_nickname": "保留", "preview": "新", "unread_count": 0},
        ],
    )
    assert {c["peer_key"] for c in dm_store.list_conversations(account_id="accF")} == {"old", "keep"}

    # 分页未完成：只看到 keep，也不能删 old
    dm_store.bulk_ingest_conversations(
        "accF",
        [{"peer_key": "keep", "peer_nickname": "保留", "preview": "新", "unread_count": 0}],
        scan_complete=False,
    )
    assert {c["peer_key"] for c in dm_store.list_conversations(account_id="accF")} == {"old", "keep"}

    # 明确全量完成：允许清理
    dm_store.bulk_ingest_conversations(
        "accF",
        [{"peer_key": "keep", "peer_nickname": "保留", "preview": "新", "unread_count": 0}],
        scan_complete=True,
    )
    assert {c["peer_key"] for c in dm_store.list_conversations(account_id="accF")} == {"keep"}


@pytest.mark.asyncio
async def test_dm_send_stops_on_recipient_change(monkeypatch):
    from unittest.mock import AsyncMock
    from platforms.douyin import dm

    box = AsyncMock()
    button = AsyncMock()
    monkeypatch.setattr(dm, "active_peer_matches", AsyncMock(side_effect=[True, False]))
    monkeypatch.setattr(dm, "_first_visible", AsyncMock(side_effect=[box, button]))
    monkeypatch.setattr(dm, "_all_visible", AsyncMock(return_value=[]))
    monkeypatch.setattr(dm, "_read_hint", AsyncMock(return_value=""))
    result = await dm.send_in_opened_conversation(object(), "test", peer_key="id:12")
    assert result.reason is DmReason.IDENTITY_MISMATCH
    button.click.assert_not_called()
    box.press.assert_not_called()


@pytest.mark.asyncio
async def test_dm_send_does_not_retry_ambiguous_dispatch(monkeypatch):
    from unittest.mock import AsyncMock
    from platforms.douyin import dm

    box = AsyncMock()
    button = AsyncMock()
    button.click.side_effect = RuntimeError("simulated dispatch error")
    monkeypatch.setattr(dm, "active_peer_matches", AsyncMock(return_value=True))
    monkeypatch.setattr(dm, "_first_visible", AsyncMock(side_effect=[box, button]))
    monkeypatch.setattr(dm, "_all_visible", AsyncMock(return_value=[]))
    monkeypatch.setattr(dm, "_read_hint", AsyncMock(return_value=""))
    result = await dm.send_in_opened_conversation(object(), "test", peer_key="id:12")
    assert result.status is DmStatus.UNCERTAIN
    button.click.assert_awaited_once()
    box.press.assert_not_called()


@pytest.mark.asyncio
async def test_dm_send_confirms_only_new_outgoing_bubble(monkeypatch):
    from unittest.mock import AsyncMock
    from platforms.douyin import dm

    box = AsyncMock()
    button = AsyncMock()
    bubble = AsyncMock()
    bubble.inner_text.return_value = "test"
    monkeypatch.setattr(dm, "active_peer_matches", AsyncMock(return_value=True))
    monkeypatch.setattr(dm, "_first_visible", AsyncMock(side_effect=[box, button]))
    monkeypatch.setattr(dm, "_all_visible", AsyncMock(side_effect=[[], [bubble]]))
    monkeypatch.setattr(dm, "_bubble_direction", AsyncMock(return_value="out"))
    monkeypatch.setattr(dm, "_read_hint", AsyncMock(return_value=""))
    result = await dm.send_in_opened_conversation(object(), "test", peer_key="id:12")
    assert result.status is DmStatus.SENT
    assert result.meta["confirmation"] == "outgoing_bubble"
    button.click.assert_awaited_once()


@pytest.mark.asyncio
async def test_dm_active_peer_requires_stable_unambiguous_identity():
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    from platforms.douyin import dm

    page = SimpleNamespace(evaluate=AsyncMock(return_value=[{"userId":"12"}, {"userId":"13"}]))
    assert not await dm.active_peer_matches(page, "id:12")
    assert not await dm.open_conversation(page, "same nickname")
    page.evaluate.return_value = [{"userId":"12", "secUid":"other-namespace"}]
    assert await dm.active_peer_matches(page, "id:12")
    assert not await dm.active_peer_matches(page, "id:13")



@pytest.mark.asyncio
async def test_dm_open_selects_by_identity_not_shared_nickname(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from platforms.douyin import dm

    target = AsyncMock()
    target.get_attribute.side_effect = lambda attr: "20" if attr == "data-user-id" else None
    nth = Mock(return_value=SimpleNamespace(element_handle=AsyncMock(return_value=target)))
    page = SimpleNamespace(
        evaluate=AsyncMock(return_value=[{"title": "same", "userId": "30"}, {"title": "same", "userId": "20"}]),
        locator=Mock(return_value=SimpleNamespace(nth=nth)),
    )
    verifies = AsyncMock(return_value=True)
    monkeypatch.setattr(dm, "active_peer_matches", verifies)
    assert await dm.open_conversation(page, "same", "id:20")
    nth.assert_called_once_with(1)
    target.click.assert_awaited_once()
    verifies.assert_awaited_once_with(page, "id:20")

    page.evaluate.return_value = [{"userId": "20"}, {"userId": "20"}]
    target.click.reset_mock()
    assert not await dm.open_conversation(page, "same", "id:20")
    target.click.assert_not_called()


@pytest.mark.asyncio
async def test_dm_automatic_reply_refuses_avatar_row_without_expected_profile(tmp_path, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from fastapi_app.services import dm_service
    from fastapi_app.tasks import concurrency_controller as controller_module

    @asynccontextmanager
    async def lease(**kwargs):
        yield

    store = _temp_pool(tmp_path, monkeypatch, "dm_reply_identity.db")
    conversation_id = store.upsert_conversation("account", "avatar:example")
    page = object()
    verify = AsyncMock(return_value=None)
    send = AsyncMock()
    monkeypatch.setattr(controller_module.concurrency_controller, "acquire_async", lease)
    monkeypatch.setattr(dm_service.dm_limits, "check", lambda *args, **kwargs: None)
    monkeypatch.setattr(dm_service.session_manager, "get", AsyncMock(
        return_value=SimpleNamespace(page=page, lock=asyncio.Lock()),
    ))
    monkeypatch.setattr(dm_service.dm_page, "verify_avatar_chat", verify)
    monkeypatch.setattr(dm_service.dm_page, "send_in_verified_chat", send)
    result = await dm_service.dm_service.reply(
        conversation_id, "message", expected_peer="url:/user/expected-peer",
    )

    assert result.reason is DmReason.IDENTITY_MISMATCH
    verify.assert_awaited_once_with(page, candidate_key="avatar:example", expected_peer="url:/user/expected-peer")
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_dm_read_thread_limits_after_ordering_newest_first_dom(monkeypatch):
    from unittest.mock import AsyncMock
    from platforms.douyin import dm

    def bubble(text, top):
        locator = AsyncMock()
        locator.inner_text.return_value = text
        locator.evaluate.side_effect = lambda script: top if "getBoundingClientRect" in script else {}
        return locator

    monkeypatch.setattr(dm, "_all_visible", AsyncMock(return_value=[
        bubble("newest", 450), bubble("previous", 350), bubble("oldest", 250),
    ]))
    monkeypatch.setattr(dm, "_bubble_direction", AsyncMock(return_value="in"))
    assert [item["content"] for item in await dm.read_thread(object(), limit=2)] == [
        "previous", "newest",
    ]


def _pb_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _pb_field(field_no: int, payload: bytes) -> bytes:
    return _pb_varint((field_no << 3) | 2) + _pb_varint(len(payload)) + payload


def _pb_scalar(field_no: int, value: int) -> bytes:
    return _pb_varint(field_no << 3) + _pb_varint(value)


def test_unread_from_protobuf():
    """合成 protobuf：验证「对方发来 且 晚于已读」才计入未读。"""
    from platforms.douyin import dm_unread

    conv_id = "0:1:5815528166:95586257102"
    my_uid = 5815528166
    peer_uid = 95586257102
    read_ts = 1_000_000

    def message(msg_id: int, ts: int, sender: int) -> bytes:
        return _pb_field(
            1,
            _pb_field(1, conv_id.encode())
            + _pb_scalar(3, msg_id)
            + _pb_scalar(4, ts)
            + _pb_scalar(7, sender),
        )

    body = message(1, read_ts - 10, peer_uid)  # 已读
    body += message(2, read_ts + 10, peer_uid)  # 未读 1
    body += message(3, read_ts + 20, peer_uid)  # 未读 2
    body += message(4, read_ts + 30, my_uid)  # 我方发出，不计

    read_body = _pb_field(
        1,
        _pb_field(1, conv_id.encode())
        + _pb_field(3, _pb_scalar(1, my_uid) + _pb_scalar(3, read_ts))
        + _pb_field(3, _pb_scalar(1, peer_uid) + _pb_scalar(3, read_ts)),
    )

    messages = dm_unread.extract_messages(body)
    assert len(messages) == 4
    reads = dm_unread.extract_read_indexes(read_body)
    assert reads[conv_id][my_uid] == read_ts

    unread = dm_unread.compute_unread(messages, reads[conv_id], my_uid)
    assert unread[conv_id] == 2
    assert dm_unread.my_uid_from_conversation_id(conv_id) == my_uid
    assert dm_unread.my_uid_from_conversation_id("7545690740400161338") is None


def _im_message(conv, mid, ts, sender):
    return _pb_field(1, _pb_field(1, conv.encode()) + _pb_scalar(3, mid)
                     + _pb_scalar(4, ts) + _pb_scalar(7, sender))


def test_dm_precise_unread_binds_participants_and_deduplicates():
    from fastapi_app.services.dm_service import DmService

    targeted = _im_message("0:1:20:10", 1, 101, 20)
    other = _im_message("0:1:10:30", 2, 901, 30) + _im_message("0:1:10:30", 3, 902, 30)
    scoped = DmService._scoped_im_messages([targeted + other, targeted], account_user_id="10", peer_key="id:20")
    result = DmService._precise_unread(
        [], scoped, account_user_id="10",
        fallback_read_ts=lambda key: 100 if key == "0:1:20:10" else 0,
    )
    assert result["unread"] == 1
    assert result["max_ts"] == 101
    for bodies, account in [([other], "10"), ([targeted], "unknown"), ([targeted + b"\x80"], "10")]:
        assert DmService._scoped_im_messages(bodies, account_user_id=account, peer_key="id:20") is None


def test_dm_sent_times_reject_unbound_or_ambiguous_records():
    from fastapi_app.services.dm_service import DmService

    ts = 1_700_000_000_000_001
    target = "0:1:10:20"
    matching = _im_message(target, 1, ts, 20)
    body = matching + _im_message(target, 2, ts, 10) + _im_message(target, 3, ts // 1000, 20)
    body += _im_message("0:1:10:30", 4, ts, 30)
    scoped = DmService._scoped_im_messages([body], account_user_id="10", peer_key="id:20")
    bubbles = [
        {"platform_message_id": "1", "direction": "in"},
        {"platform_message_id": "2", "direction": "in"},
        {"platform_message_id": "3", "direction": "in"},
        {"platform_message_id": "4", "direction": "in"},
        {"platform_message_id": "5", "direction": "in", "sent_at": "2023-11-15T06:13:20+08:00"},
        {"platform_message_id": "6", "direction": "in", "sent_at": "2023-11-15T06:13:20"},
        {"direction": "in"},
    ]
    DmService._attach_sent_times(bubbles, scoped, account_user_id="10")
    assert [bubble["sent_at"] for bubble in bubbles] == [
        "2023-11-14T22:13:20.000001+00:00", None, None, None, "2023-11-14T22:13:20+00:00", None, None,
    ]
    duplicate_bubbles = [{"platform_message_id": "1", "direction": "in"} for _ in range(2)]
    DmService._attach_sent_times(duplicate_bubbles, scoped, account_user_id="10")
    assert all(bubble["sent_at"] is None for bubble in duplicate_bubbles)
    for conflict in [_im_message(target, 1, ts + 1, 20), _im_message("0:1:20:10", 1, ts, 20)]:
        assert DmService._scoped_im_messages([matching, conflict], account_user_id="10", peer_key="id:20") is None


@pytest.mark.asyncio
async def test_dm_sync_then_list_messages_serves_verified_times(tmp_path, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx
    from fastapi import FastAPI
    from fastapi_app.api.v1.dm import router
    from fastapi_app.services import dm_service
    from fastapi_app.tasks import concurrency_controller as controller_module

    @asynccontextmanager
    async def lease(**kwargs):
        yield

    store = _temp_pool(tmp_path, monkeypatch, "dm_sync_times.db")
    conv = store.upsert_conversation("account", "id:20")
    bubbles = [
        {"content": "same", "direction": "in", "platform_message_id": "1"},
        {"content": "same", "direction": "in", "platform_message_id": "2"},
        {"content": "no timestamp", "direction": "in"},
    ]
    assert store.ingest_messages(conv, "account", "id:20", bubbles) == 3
    captured = (
        _im_message("0:1:10:20", 1, 1_700_000_000_000_000, 20)
        + _im_message("0:1:10:20", 2, 1_700_000_002_000_000, 20)
    )
    handlers = {}
    page = SimpleNamespace(
        on=lambda event, handler: handlers.update({event: handler}),
        remove_listener=lambda event, handler: handlers.pop(event),
    )

    async def read_thread(page, limit):
        handlers["response"](SimpleNamespace(
            url="https://imapi.douyin.com/v1/message/get_by_conversation",
            status=200, body=AsyncMock(return_value=captured),
        ))
        return [dict(bubble) for bubble in bubbles]

    monkeypatch.setattr(controller_module.concurrency_controller, "acquire_async", lease)
    monkeypatch.setattr(dm_service.session_manager, "get", AsyncMock(return_value=SimpleNamespace(
        lock=asyncio.Lock(), page=page, platform_user_id="10",
    )))
    monkeypatch.setattr(dm_service.dm_page, "active_peer_matches", AsyncMock(return_value=True))
    monkeypatch.setattr(dm_service.dm_page, "read_thread", read_thread)
    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        sync = await client.post(f"/conversations/{conv}/sync-messages")
        response = await client.get(f"/conversations/{conv}/messages")
    assert sync.status_code == response.status_code == 200
    assert sync.json()["data"]["written"] == 0
    assert sync.json()["data"]["unread_source"] == "seed"
    assert [item["sent_at"] for item in response.json()["data"]["items"]] == [
        "2023-11-14T22:13:20+00:00", "2023-11-14T22:13:22+00:00", None,
    ]
    assert handlers == {}


def test_dm_read_cursor_ignores_legacy_unbound_timestamp(tmp_path, monkeypatch):
    store = _temp_pool(tmp_path, monkeypatch, "legacy_cursor.db")
    local = store.upsert_conversation("account", "id:20")
    platform = "0:1:10:20"
    with store.main_db_pool.get_connection() as conn:
        conn.execute("UPDATE dm_conversations SET last_read_ts=999 WHERE id=?", (local,))
        conn.commit()
    assert store.get_last_read_ts(local, platform) == 0
    store.set_last_read_ts(local, 100, platform)
    store.set_last_read_ts(local, 90, platform)
    assert store.get_last_read_ts(local, platform) == 100
    assert store.get_last_read_ts(local, "0:1:10:30") == 0


@pytest.mark.asyncio
async def test_dm_monitor_retries_failed_ingest_without_second_read(monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from types import SimpleNamespace
    from contextlib import asynccontextmanager
    import asyncio
    from fastapi_app.services import dm_monitor, dm_service
    from fastapi_app.tasks import concurrency_controller as controller_module

    @asynccontextmanager
    async def lease(**kwargs):
        assert kwargs["wait"] is False
        yield

    session = SimpleNamespace(lock=asyncio.Lock(), page=object())
    rows = [{"peer_key": "id:20", "peer_nickname": "test", "preview": "message", "unread_count": 1}]
    read = AsyncMock(return_value=rows)
    save = Mock(side_effect=[RuntimeError("simulated DB lock"), 1])
    monkeypatch.setattr(controller_module.concurrency_controller, "acquire_async", lease)
    monkeypatch.setattr(dm_service.session_manager, "get", AsyncMock(return_value=session))
    monkeypatch.setattr(dm_service.dm_page, "dm_page_is_ready", AsyncMock(return_value=True))
    monkeypatch.setattr(dm_service.dm_page, "read_rows_bulk", read)
    monkeypatch.setattr(dm_service.dm_store, "bulk_ingest_conversations", save)
    monkeypatch.setattr(dm_service.dm_store, "count_unread", Mock(return_value=1))
    monkeypatch.setattr(dm_monitor, "_signatures", {})

    first = await dm_monitor.poll_once("test")
    assert not first["success"]
    assert "test" not in dm_monitor._signatures
    second = await dm_monitor.poll_once("test")
    assert second["success"] and second["changed"]
    assert second["scan_complete"] is False
    third = await dm_monitor.poll_once("test")
    assert third["success"] and not third["changed"]
    assert read.await_count == 3
    assert save.call_count == 2
    assert all("scan_complete" not in call.kwargs for call in save.call_args_list)


@pytest.mark.asyncio
async def test_dm_manual_scan_preserves_history_even_if_dom_reaches_bottom(tmp_path, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from fastapi_app.services import dm_service
    from fastapi_app.tasks import concurrency_controller as controller_module

    @asynccontextmanager
    async def lease(**kwargs):
        yield

    store = _temp_pool(tmp_path, monkeypatch, "manual_scan.db")
    store.upsert_conversation("test", "older")
    rows = [{"peer_key": "id:20", "peer_nickname": "test", "preview": "", "unread_count": 0}]
    monkeypatch.setattr(controller_module.concurrency_controller, "acquire_async", lease)
    monkeypatch.setattr(dm_service.session_manager, "get", AsyncMock(
        return_value=SimpleNamespace(lock=asyncio.Lock(), page=object()),
    ))
    monkeypatch.setattr(dm_service.dm_page, "open_dm_page", AsyncMock(return_value=True))
    monkeypatch.setattr(dm_service.dm_page, "read_conversations", AsyncMock(return_value=rows))
    monkeypatch.setattr(dm_service.dm_page, "read_conversations_paged", AsyncMock(
        return_value={"items": rows, "complete": True},
    ))
    result = await dm_service.dm_service.scan_account("test")
    assert result["success"] and result["scan_complete"] is False
    assert {item["peer_key"] for item in store.list_conversations(account_id="test")} == {"older", "id:20"}


def test_store_set_unread_marks_source(tmp_path, monkeypatch):
    dm_store = _temp_pool(tmp_path, monkeypatch, "dm_set_unread.db")
    conv_id = dm_store.upsert_conversation("accU2", "peerU2", nickname="小D", preview="hi")

    dm_store.set_unread(conv_id, 7)
    row = dm_store.get_conversation(conv_id)
    assert row["unread_count"] == 7
    assert int(row.get("unread_is_inferred") or 0) == 0

    dm_store.set_unread(conv_id, 1, inferred=True)
    row = dm_store.get_conversation(conv_id)
    assert row["unread_count"] == 1
    assert int(row.get("unread_is_inferred") or 0) == 1


def test_store_roundtrip(tmp_path, monkeypatch):
    """用临时数据库验证会话/消息/任务往返。"""
    db_file = tmp_path / "dm_test.db"

    import fastapi_app.db.session as session_module

    class _Pool:
        def get_connection(self):
            import sqlite3
            from contextlib import contextmanager

            @contextmanager
            def _cm():
                conn = sqlite3.connect(str(db_file), check_same_thread=False)
                conn.row_factory = sqlite3.Row
                try:
                    yield conn
                finally:
                    conn.close()

            return _cm()

    monkeypatch.setattr(session_module, "main_db_pool", _Pool())

    from fastapi_app.services import dm_store

    monkeypatch.setattr(dm_store, "main_db_pool", session_module.main_db_pool)
    dm_store._initialized = False
    dm_store.ensure_schema(force=True)

    conv_id = dm_store.upsert_conversation(
        "acc1", "peer1", nickname="小明", preview="在吗", unread_count=3
    )
    assert conv_id > 0
    assert dm_store.count_unread("acc1") == 3

    stored = dm_store.add_message(
        conv_id, "acc1", "peer1", "in", "在吗", preview_hash="hash-1"
    )
    assert stored is not None
    # 同一 preview_hash 重复写入应被唯一索引挡住
    assert dm_store.add_message(conv_id, "acc1", "peer1", "in", "在吗", preview_hash="hash-1") is None

    task_id = dm_store.create_task("acc1", "peer1", "你好", conversation_id=conv_id)
    dm_store.finish_task(task_id, "sent", reason="", detail="bubble_confirmed")
    assert dm_store.count_tasks_by_status("acc1") == {"sent": 1}

    items = dm_store.list_conversations(account_id="acc1")
    assert len(items) == 1 and items[0]["peer_nickname"] == "小明"

    dm_store.upsert_conversation("acc1", "old-peer", nickname="历史会话")
    dm_store.bulk_ingest_conversations(
        "acc1",
        [{"peer_key": "peer1", "peer_nickname": "小明", "preview": "更新", "unread_count": 1}],
    )
    assert {item["peer_key"] for item in dm_store.list_conversations(account_id="acc1")} == {
        "peer1",
        "old-peer",
    }

    dm_store.mark_read(conv_id)
    assert dm_store.count_unread("acc1") == 0
