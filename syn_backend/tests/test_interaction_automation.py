from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi_app.db.session import ConnectionPool
from fastapi_app.services import interaction_store
from fastapi_app.services.interaction_service import dispatch_pending_jobs, process_comment_event, process_dm_messages
from myUtils.dm_result import DmResult
import pytest


def _use_temp_db(tmp_path, monkeypatch):
    pool = ConnectionPool(str(tmp_path / "interaction.db"), pool_size=2)
    monkeypatch.setattr(interaction_store, "main_db_pool", pool)
    monkeypatch.setattr(interaction_store, "_initialized", False)


def test_dm_event_is_deduplicated_and_creates_lead(tmp_path, monkeypatch):
    _use_temp_db(tmp_path, monkeypatch)
    task = interaction_store.create_task(
        name="私信自动回复",
        account_scope=["account-1"],
        triggers=["dm"],
        filters={"keywords": ["价格"]},
        actions=[{"type": "send_dm", "content": "你好，{nickname}"}],
        enabled=True,
    )

    message = {
        "direction": "in",
        "content": "请问价格？",
        "platform_message_id": "message-1",
        "sent_at": "2099-01-01T00:00:00+00:00",
    }
    first = process_dm_messages(
        account_id="account-1", conversation_id=3, peer_key="id:peer-1",
        nickname="小明", messages=[message],
    )
    second = process_dm_messages(
        account_id="account-1", conversation_id=3, peer_key="id:peer-1",
        nickname="小明", messages=[message],
    )

    assert task["id"] == 1
    assert first == {"events": 1, "jobs": 1, "leads": 1}
    assert second["events"] == 0
    assert second["jobs"] == 0
    assert len(interaction_store.claim_pending_jobs(10)) == 1
    assert len(interaction_store.list_leads(owner_account_id="account-1")) == 1


def test_task_does_not_replay_messages_before_task_creation(tmp_path, monkeypatch):
    _use_temp_db(tmp_path, monkeypatch)
    interaction_store.create_task(
        name="只处理新私信",
        triggers=["dm"],
        actions=[{"type": "send_dm", "content": "收到"}],
        enabled=True,
    )
    result = process_dm_messages(
        account_id="account-1", conversation_id=3, peer_key="id:peer-1",
        messages=[{
            "direction": "in",
            "content": "历史消息",
            "platform_message_id": "old-1",
            "sent_at": "2000-01-01T00:00:00+00:00",
        }],
    )
    assert result == {"events": 0, "jobs": 0, "leads": 0}


def test_dm_undated_message_requires_new_inbound_preview_and_allowed_peer(tmp_path, monkeypatch):
    _use_temp_db(tmp_path, monkeypatch)
    allowed = "url:/user/test-peer"
    interaction_store.create_task(
        name="仅指定来信人",
        triggers=["dm"],
        filters={"peer_keys": [allowed], "keywords": ["验收"]},
        actions=[{"type": "reply_dm", "content": "收到"}],
        enabled=True,
    )
    incoming = {"direction": "in", "content": "验收"}
    now = datetime.now(timezone.utc) + timedelta(seconds=1)

    def run(peer=allowed, messages=(incoming,), preview=None):
        return process_dm_messages(
            account_id="account-1", conversation_id=3, peer_key=peer,
            messages=messages, new_preview=preview,
        )["jobs"]

    assert run() == 0
    assert run(peer="url:/user/other", preview=("验收", now)) == 0
    assert run(messages=(incoming, {"direction": "out", "content": "验收"}), preview=("验收", now)) == 0
    assert run(preview=("另外一条", now)) == 0
    assert run(preview=("验收", now - timedelta(days=1))) == 0
    assert run(preview=("验收", now)) == 1
    assert run(preview=("验收", now)) == 0


def test_monitor_config_is_persistent(tmp_path, monkeypatch):
    _use_temp_db(tmp_path, monkeypatch)
    saved = interaction_store.update_monitor_config(
        enabled=True, poll_seconds=45, account_limit=4, conversation_limit=80,
    )
    loaded = interaction_store.get_monitor_config()
    assert saved["enabled"] is True
    assert loaded["poll_seconds"] == 45
    assert loaded["account_limit"] == 4
    assert loaded["conversation_limit"] == 80


def test_comment_event_uses_same_task_and_lead_queue(tmp_path, monkeypatch):
    _use_temp_db(tmp_path, monkeypatch)
    interaction_store.create_task(
        name="评论转私信",
        account_scope=["account-1"],
        triggers=["comment"],
        filters={"keywords": ["怎么买"]},
        actions=[{"type": "reply_comment", "content": "可以这样回复：{content}"}],
        enabled=True,
    )
    result = process_comment_event({
        "id": 9,
        "account_id": "account-1",
        "video_id": "video-1",
        "comment_id": "comment-1",
        "comment_level": 1,
        "commenter_id": "user-1",
        "commenter_name": "小明",
        "comment_text": "怎么买？",
        "is_author_comment": False,
    })
    assert result == {"events": 1, "jobs": 1, "leads": 1}
    jobs = interaction_store.claim_pending_jobs(10)
    assert len(jobs) == 1
    assert jobs[0]["action_type"] == "reply_comment"


def test_task_send_guard_enforces_daily_limit_and_interval(tmp_path, monkeypatch):
    _use_temp_db(tmp_path, monkeypatch)
    task = interaction_store.create_task(
        name="私信限流", daily_limit=1, interval_seconds=60, enabled=True,
        triggers=["dm"], actions=[{"type": "send_dm", "content": "收到"}],
    )
    assert interaction_store.task_send_guard(task["id"], daily_limit=1, interval_seconds=60)["allowed"]
    interaction_store.create_action_job(
        task_id=task["id"], event_id=1,
        action={"type": "send_dm", "content": "收到"},
        event={"account_id": "account-1", "conversation_id": 3, "peer_key": "id:p"},
    )
    with interaction_store.main_db_pool.get_connection() as conn:
        conn.execute("UPDATE interaction_action_jobs SET status='sent' WHERE id=1")
        conn.commit()
    guard = interaction_store.task_send_guard(task["id"], daily_limit=1, interval_seconds=60)
    assert guard["allowed"] is False and guard["reason"] == "daily_limit"


def test_running_job_stale_after_restart_is_failed_without_replay(tmp_path, monkeypatch):
    _use_temp_db(tmp_path, monkeypatch)
    task = interaction_store.create_task(
        name="中断恢复", triggers=["dm"],
        actions=[{"type": "send_dm", "content": "收到"}], enabled=True,
    )
    interaction_store.create_action_job(
        task_id=task["id"], event_id=1,
        action={"type": "send_dm", "content": "收到"},
        event={"account_id": "account-1", "conversation_id": 3, "peer_key": "id:p"},
    )
    with interaction_store.main_db_pool.get_connection() as conn:
        conn.execute(
            "UPDATE interaction_action_jobs SET status='running', updated_at='2000-01-01 00:00:00' WHERE id=1"
        )
        conn.commit()
    assert interaction_store.claim_pending_jobs(10) == []
    with interaction_store.main_db_pool.get_connection() as conn:
        row = conn.execute("SELECT status, error FROM interaction_action_jobs WHERE id=1").fetchone()
    assert row["status"] == "failed"
    assert "未自动重发" in row["error"]


@pytest.mark.asyncio
async def test_agent_action_calls_existing_model_manager_before_dm_send(tmp_path, monkeypatch):
    _use_temp_db(tmp_path, monkeypatch)
    agent = interaction_store.create_agent(
        name="客服智能体",
        identity="品牌客服",
        profession="销售顾问",
        target_customer="咨询价格的用户",
    )
    interaction_store.create_task(
        name="AI 私信回复",
        account_scope=["account-1"],
        triggers=["dm"],
        agent_id=agent["id"],
        actions=[{"type": "send_dm", "use_agent": True}],
        enabled=True,
    )
    process_dm_messages(
        account_id="account-1", conversation_id=3, peer_key="id:peer-1",
        nickname="小明", messages=[{
            "direction": "in", "content": "请问价格？", "platform_message_id": "m-ai-1",
            "sent_at": "2099-01-01T00:00:00+00:00",
        }],
    )

    class FakeModelManager:
        async def call_current_model(self, *, messages, temperature, max_tokens):
            assert messages[0]["role"] == "system"
            assert "品牌客服" in messages[1]["content"]
            return {"status": "success", "content": "你好，我可以帮你介绍价格方案。"}

    async def fake_reply(conversation_id, content, *, expected_peer):
        assert conversation_id == 3
        assert expected_peer == "id:peer-1"
        assert content.startswith("你好")
        return DmResult.sent("fake")

    monkeypatch.setattr("ai_service.model_manager.get_model_manager", lambda: FakeModelManager())
    from fastapi_app.services.dm_service import dm_service
    monkeypatch.setattr(dm_service, "reply", fake_reply)
    result = await dispatch_pending_jobs()
    assert result["sent"] == 1


@pytest.mark.asyncio
async def test_agent_action_does_not_send_when_provider_is_missing(tmp_path, monkeypatch):
    _use_temp_db(tmp_path, monkeypatch)
    agent = interaction_store.create_agent(name="无供应商测试")
    interaction_store.create_task(
        name="AI 失败不发送",
        account_scope=["account-1"],
        triggers=["dm"],
        agent_id=agent["id"],
        actions=[{"type": "send_dm", "use_agent": True}],
        enabled=True,
    )
    process_dm_messages(
        account_id="account-1", conversation_id=4, peer_key="id:peer-2",
        messages=[{
            "direction": "in", "content": "你好", "platform_message_id": "m-ai-2",
            "sent_at": "2099-01-01T00:00:00+00:00",
        }],
    )

    class MissingProvider:
        async def call_current_model(self, **kwargs):
            return {"status": "failed", "error": "No AI provider configured"}

    async def should_not_send(*args, **kwargs):
        raise AssertionError("provider failure must not reach the DM sender")

    monkeypatch.setattr("ai_service.model_manager.get_model_manager", lambda: MissingProvider())
    from fastapi_app.services.dm_service import dm_service
    monkeypatch.setattr(dm_service, "reply", should_not_send)
    result = await dispatch_pending_jobs()
    assert result["sent"] == 0
    assert result["failed"] == 1


@pytest.mark.asyncio
async def test_unified_comment_action_reuses_existing_comment_reply_service(tmp_path, monkeypatch):
    _use_temp_db(tmp_path, monkeypatch)
    interaction_store.create_task(
        name="统一评论回复",
        account_scope=["account-1"],
        triggers=["comment"],
        actions=[{"type": "reply_comment", "content": "感谢你的提问"}],
        enabled=True,
    )
    process_comment_event({
        "id": 88,
        "account_id": "account-1",
        "video_id": "video-1",
        "comment_id": "comment-88",
        "comment_level": 1,
        "commenter_id": "user-88",
        "commenter_name": "测试用户",
        "comment_text": "想了解一下",
        "is_author_comment": False,
    })

    from fastapi_app.services.comment_reply_service import comment_reply_service

    async def fake_existing_comment_api(comment_db_id, *, reply_text, send=True, ai_job=False):
        assert comment_db_id == 88
        assert reply_text == "感谢你的提问"
        assert send is True
        return {"sent": True, "comment": {"id": comment_db_id}, "platform_response": {"provider": "existing"}}

    monkeypatch.setattr(comment_reply_service, "reply_to_comment", fake_existing_comment_api)
    result = await dispatch_pending_jobs()
    assert result["sent"] == 1


@pytest.mark.asyncio
async def test_dm_monitor_ingests_changed_peer_and_dispatches_reply(tmp_path, monkeypatch):
    _use_temp_db(tmp_path, monkeypatch)
    from fastapi_app.services import dm_monitor
    from fastapi_app.services.dm_service import dm_service
    from fastapi_app.services import dm_store

    interaction_store.create_task(
        name="监控自动回复",
        account_scope=["account-1"],
        triggers=["dm"],
        filters={"keywords": ["价格"]},
        actions=[{"type": "send_dm", "content": "收到：{content}"}],
        enabled=True,
    )

    preview = "旧消息"

    async def fake_scan(account_id, *, limit, light, should_ingest):
        rows = [{
            "peer_key": "id:peer-1", "peer_nickname": "小明",
            "preview": preview, "unread_count": 1,
        }]
        assert should_ingest(rows) is True
        return {"success": True, "changed": True, "rows": rows}

    async def fake_sync(conversation_id, *, limit, trigger_automation, new_preview):
        assert conversation_id == 7
        assert trigger_automation is True
        if preview == "旧消息":
            assert new_preview is None
        else:
            assert new_preview[0] == preview
            assert new_preview[1].tzinfo is timezone.utc
        return {"automation": {"events": 1, "jobs": 1, "leads": 1}}

    async def fake_dispatch():
        return {"sent": 1, "uncertain": 0, "failed": 0}

    monkeypatch.setattr(dm_monitor, "runtime_config", lambda: {
        "enabled": True, "poll_seconds": 30, "account_limit": 1,
        "conversation_limit": 20,
    })
    monkeypatch.setattr(dm_service, "scan_account", fake_scan)
    monkeypatch.setattr(dm_store, "get_conversation_by_peer", lambda account_id, peer_key: {"id": 7})
    monkeypatch.setattr(dm_service, "sync_thread", fake_sync)
    monkeypatch.setattr(
        "fastapi_app.services.interaction_service.dispatch_pending_jobs",
        fake_dispatch,
    )

    monkeypatch.setattr(dm_monitor, "_signatures", {})
    await dm_monitor.poll_once("account-1")
    preview = "请问价格？"
    result = await dm_monitor.poll_once("account-1")
    assert result["changed"] is True
    assert result["automation"] == {
        "events": 1, "jobs": 1, "leads": 1,
        "sent": 1, "uncertain": 0, "failed": 0,
    }
