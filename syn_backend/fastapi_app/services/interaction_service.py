"""统一互动事件和动作执行服务。

第一阶段只接入抖音私信。评论、点赞、关注和其它来源可以复用同一套
事件/任务合同，再分别接入自己的平台执行器。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from fastapi_app.core.logger import logger
from fastapi_app.services import interaction_store


def _parse_time(value: Any) -> Optional[datetime]:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        # Task timestamps are written in the host's local time.
        return parsed.astimezone(timezone.utc)
    return parsed.astimezone(timezone.utc)


def _matches_filters(content: str, filters: Dict[str, Any]) -> bool:
    filters = filters or {}
    text = str(content or "").strip()
    min_length = int(filters.get("min_length") or 0)
    if len(text) < max(0, min_length):
        return False
    keywords = [str(item).strip() for item in (filters.get("keywords") or []) if str(item).strip()]
    if keywords:
        mode = str(filters.get("match_mode") or "any").strip().lower()
        if mode == "regex":
            try:
                if not any(re.search(item, text, re.IGNORECASE) for item in keywords):
                    return False
            except re.error:
                return False
        elif mode == "all":
            if not all(item.casefold() in text.casefold() for item in keywords):
                return False
        elif not any(item.casefold() in text.casefold() for item in keywords):
            return False
    excluded = [str(item).strip() for item in (filters.get("exclude_keywords") or []) if str(item).strip()]
    if any(item.casefold() in text.casefold() for item in excluded):
        return False
    return True


def _render_content(action: Dict[str, Any], event: Dict[str, Any]) -> str:
    template = str(action.get("content") or action.get("template") or "").strip()
    if not template:
        return ""
    values = {
        "content": str(event.get("content") or ""),
        "nickname": str(event.get("nickname") or ""),
        "peer_key": str(event.get("peer_key") or ""),
        "account_id": str(event.get("account_id") or ""),
    }
    try:
        return template.format(**values).strip()
    except (KeyError, ValueError):
        # 未知占位符不能阻断任务，保留原文让用户能在任务记录中定位配置问题。
        return template


def _event_dedupe_key(account_id: str, conversation_id: Any, message: Dict[str, Any]) -> str:
    platform_id = str(message.get("platform_message_id") or "").strip()
    if platform_id:
        return f"douyin:dm:{account_id}:{conversation_id}:{platform_id}"
    content = str(message.get("content") or "").strip()
    sent_at = str(message.get("sent_at") or message.get("created_at") or "").strip()
    return f"douyin:dm:{account_id}:{conversation_id}:{sent_at}:{content[:180]}"


def _task_accepts_message(
    task: Dict[str, Any], message_time: Optional[datetime], observed_at: Optional[datetime]
) -> bool:
    """首次启用任务时不要把整段历史私信当成新消息自动回复。"""
    created_at = _parse_time(task.get("created_at"))
    if created_at is None:
        return False
    if message_time is not None:
        return message_time >= created_at
    return observed_at is not None and observed_at > created_at


def process_dm_messages(
    *, account_id: str, conversation_id: int, peer_key: str,
    nickname: str = "", messages: Iterable[Dict[str, Any]],
    new_preview: Optional[tuple[str, datetime]] = None,
) -> Dict[str, int]:
    """把新增入站消息转为事件和待执行动作。

    事件以平台消息 ID 去重；同一条消息可以命中多个任务，但不会重复入库。
    """
    account_id = str(account_id or "").strip()
    if not account_id:
        return {"events": 0, "jobs": 0, "leads": 0}
    tasks = interaction_store.enabled_tasks_for_event(
        platform="douyin", account_id=account_id, event_type="dm"
    )
    if not tasks:
        return {"events": 0, "jobs": 0, "leads": 0}

    counters = {"events": 0, "jobs": 0, "leads": 0}
    messages = list(messages)
    for index, message in enumerate(messages):
        if str(message.get("direction") or "").lower() != "in":
            continue
        content = str(message.get("content") or "").strip()
        if not content:
            continue
        message_time = _parse_time(message.get("sent_at") or message.get("created_at"))
        observed_at = (
            new_preview[1] if new_preview and index == len(messages) - 1
            and content == new_preview[0] else None
        )
        matched_tasks = [
            task for task in tasks
            if _task_accepts_message(task, message_time, observed_at)
            and (
                "peer_keys" not in (task.get("filters") or {})
                or (
                    isinstance(task["filters"]["peer_keys"], list)
                    and peer_key in task["filters"]["peer_keys"]
                )
            )
            and _matches_filters(content, task.get("filters") or {})
        ]
        if not matched_tasks:
            # 不把任务启用前的历史消息写成事件，避免首次启动重放旧消息。
            continue

        event = {
            "platform": "douyin",
            "event_type": "dm",
            "account_id": account_id,
            "conversation_id": int(conversation_id),
            "peer_key": peer_key,
            "source_id": str(message.get("platform_message_id") or ""),
            "user_key": peer_key,
            "nickname": nickname,
            "content": content,
            "occurred_at": message.get("sent_at") or message.get("created_at"),
            "payload": message,
            "dedupe_key": _event_dedupe_key(account_id, conversation_id, message),
        }
        event_id, inserted = interaction_store.insert_event(event)
        if inserted:
            counters["events"] += 1

        for task in matched_tasks:
            lead_id = interaction_store.upsert_lead(
                platform="douyin",
                owner_account_id=account_id,
                target_user_key=peer_key,
                peer_key=peer_key,
                nickname=nickname,
                source="dm",
                source_id=str(message.get("platform_message_id") or ""),
                content=content,
                payload=message,
            )
            if lead_id:
                counters["leads"] += 1
            for action in task.get("actions") or []:
                action = action if isinstance(action, dict) else {"type": str(action)}
                action_type = str(action.get("type") or action.get("action") or "").strip().lower()
                if action_type not in {"send_dm", "reply_dm"}:
                    # 其它动作在后续接入对应执行器时复用同一个 job 表。
                    continue
                use_agent = bool(action.get("use_agent"))
                rendered = _render_content(action, event)
                if not rendered and not use_agent:
                    logger.warning("[Interaction] task=%s 的私信动作没有内容，已跳过", task.get("id"))
                    continue
                job_id = interaction_store.create_action_job(
                    task_id=int(task["id"]),
                    event_id=event_id,
                    action={"type": "send_dm", "content": rendered, "use_agent": use_agent},
                    event=event,
                )
                if job_id:
                    counters["jobs"] += 1
    return counters


def process_comment_event(comment: Dict[str, Any]) -> Dict[str, int]:
    """把一级用户评论接入统一互动事件和线索库。"""
    if bool(comment.get("is_author_comment")) or int(comment.get("comment_level") or 1) != 1:
        return {"events": 0, "jobs": 0, "leads": 0}
    account_id = str(comment.get("account_id") or "").strip()
    content = str(comment.get("comment_text") or "").strip()
    if not account_id or not content:
        return {"events": 0, "jobs": 0, "leads": 0}
    tasks = interaction_store.enabled_tasks_for_event(
        platform="douyin", account_id=account_id, event_type="comment"
    )
    matched_tasks = [task for task in tasks if _matches_filters(content, task.get("filters") or {})]
    if not matched_tasks:
        return {"events": 0, "jobs": 0, "leads": 0}
    user_key = str(comment.get("commenter_id") or comment.get("commenter_name") or "").strip()
    if not user_key:
        user_key = f"comment:{comment.get('comment_id')}"
    event = {
        "platform": "douyin",
        "event_type": "comment",
        "account_id": account_id,
        "conversation_id": int(comment.get("id") or 0) or None,
        "peer_key": user_key,
        "source_id": str(comment.get("comment_id") or ""),
        "user_key": user_key,
        "nickname": str(comment.get("commenter_name") or ""),
        "content": content,
        "occurred_at": comment.get("comment_time") or comment.get("collected_at"),
        "payload": comment,
        "dedupe_key": f"douyin:comment:{account_id}:{comment.get('video_id')}:{comment.get('comment_id')}",
    }
    event_id, inserted = interaction_store.insert_event(event)
    counters = {"events": 1 if inserted else 0, "jobs": 0, "leads": 0}
    lead_id = interaction_store.upsert_lead(
        platform="douyin",
        owner_account_id=account_id,
        target_user_key=user_key,
        peer_key=user_key,
        nickname=str(comment.get("commenter_name") or ""),
        source="comment",
        source_id=str(comment.get("comment_id") or ""),
        content=content,
        payload=comment,
    )
    if lead_id:
        counters["leads"] += 1
    for task in matched_tasks:
        for action in task.get("actions") or []:
            action = action if isinstance(action, dict) else {"type": str(action)}
            action_type = str(action.get("type") or action.get("action") or "").strip().lower()
            if action_type not in {"reply_comment", "comment_reply"}:
                continue
            use_agent = bool(action.get("use_agent"))
            rendered = _render_content(action, event)
            if (not rendered and not use_agent) or not event.get("conversation_id"):
                continue
            job_id = interaction_store.create_action_job(
                task_id=int(task["id"]), event_id=event_id,
                action={"type": "reply_comment", "content": rendered, "use_agent": use_agent}, event=event,
            )
            if job_id:
                counters["jobs"] += 1
    return counters


async def dispatch_pending_jobs(limit: int = 20) -> Dict[str, int]:
    """执行统一动作队列中当前已支持的私信动作。"""
    jobs = interaction_store.claim_pending_jobs(limit)
    counters = {"sent": 0, "uncertain": 0, "failed": 0, "skipped": 0}
    if not jobs:
        return counters

    from fastapi_app.services.dm_service import dm_service

    async def agent_content(job: Dict[str, Any]) -> str:
        task = interaction_store.get_task(int(job.get("task_id") or 0)) or {}
        agent_id = task.get("agent_id")
        if not agent_id:
            raise ValueError("互动任务未绑定 AI 智能体")
        agent = interaction_store.get_agent(int(agent_id))
        event = interaction_store.get_event(int(job.get("event_id") or 0)) or {}
        if not agent or not agent.get("enabled"):
            raise ValueError("AI 智能体不存在或已停用")
        from ai_service.model_manager import get_model_manager

        system_prompt = (
            "你是一个社交平台客服文案生成器。根据给定的账号身份、职业、行业、目标客户和用户消息，"
            "生成一条简体中文回复。只输出最终回复正文，不要解释、不要 Markdown、不要 JSON、不要命令标记。"
            "不能编造价格、库存、承诺、联系方式或平台政策；信息不足时用简短、礼貌的方式引导用户补充信息。"
        )
        context = {
            "agent": {
                "name": agent.get("name"),
                "identity": agent.get("identity"),
                "profession": agent.get("profession"),
                "industry": agent.get("industry"),
                "target_customer": agent.get("target_customer"),
                "tone": agent.get("tone"),
                "system_prompt": agent.get("system_prompt"),
            },
            "event_type": event.get("event_type"),
            "account_id": event.get("account_id"),
            "nickname": event.get("payload", {}).get("nickname") or event.get("payload", {}).get("commenter_name") or "",
            "user_message": event.get("content") or "",
        }
        result = await get_model_manager().call_current_model(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
            ],
            temperature=0.35,
            max_tokens=240,
        )
        if str(result.get("status") or "") != "success":
            raise ValueError(str(result.get("error") or "AI 模型调用失败"))
        content = str(result.get("content") or "").strip()
        if content.startswith("```"):
            content = content.strip("`").replace("text\n", "", 1).strip()
        if content.startswith("{"):
            try:
                parsed = json.loads(content)
                content = str(parsed.get("reply") or parsed.get("content") or "").strip()
            except json.JSONDecodeError:
                pass
        if not content:
            raise ValueError("AI 模型返回空内容")
        if "[EXEC]" in content or len(content) > 500:
            raise ValueError("AI 模型返回内容未通过安全校验")
        return content

    for job in jobs:
        action_type = str(job.get("action_type") or "").strip().lower()
        if action_type not in {"send_dm", "reply_dm", "reply_comment", "comment_reply"}:
            interaction_store.finish_job(job["id"], "skipped", error="暂未接入该动作执行器")
            counters["skipped"] += 1
            continue
        conversation_id = job.get("conversation_id")
        content = str(job.get("content") or "").strip()
        if bool(job.get("use_agent")):
            try:
                content = await agent_content(job)
            except Exception as exc:
                interaction_store.finish_job(job["id"], "failed", error=str(exc))
                counters["failed"] += 1
                continue
        if not conversation_id or not content:
            interaction_store.finish_job(job["id"], "failed", error="缺少会话或消息内容")
            counters["failed"] += 1
            continue
        task = interaction_store.get_task(int(job.get("task_id") or 0)) or {}
        if not task.get("enabled"):
            interaction_store.finish_job(job["id"], "skipped", error="互动任务已停用")
            counters["skipped"] += 1
            continue
        guard = interaction_store.task_send_guard(
            int(job.get("task_id") or 0),
            daily_limit=int(task.get("daily_limit") or 0),
            interval_seconds=int(task.get("interval_seconds") or 0),
        )
        if not guard.get("allowed"):
            reason = str(guard.get("reason") or "rate_limit")
            if reason == "interval":
                interaction_store.defer_job(
                    job["id"],
                    retry_after=int(guard.get("retry_after") or 1),
                    error="任务发送间隔限制，已延后执行",
                )
            else:
                interaction_store.finish_job(job["id"], "skipped", error="任务已达到每日私信上限")
            counters["skipped"] += 1
            continue
        try:
            if action_type in {"reply_comment", "comment_reply"}:
                from fastapi_app.services.comment_reply_service import comment_reply_service

                result = await comment_reply_service.reply_to_comment(
                    int(conversation_id), reply_text=content, send=True,
                )
                status = "sent" if result.get("sent") else "failed"
                result_payload = result
                error_text = "" if result.get("sent") else str((result.get("comment") or {}).get("reply_error") or "评论回复失败")
            else:
                result = await dm_service.reply(
                    int(conversation_id), content, expected_peer=str(job.get("peer_key") or ""),
                )
                status = str(result.status.value)
                result_payload = result.as_dict()
                error_text = str(result.detail or "")
                if not error_text and result.reason:
                    error_text = result.reason.value
            interaction_store.finish_job(job["id"], status, result=result_payload, error=error_text)
            if status == "sent":
                counters["sent"] += 1
            elif status == "uncertain":
                counters["uncertain"] += 1
            else:
                counters["failed"] += 1
        except Exception as exc:  # pragma: no cover - platform failures are runtime-specific
            logger.exception("[Interaction] DM action failed job=%s", job.get("id"))
            interaction_store.finish_job(job["id"], "failed", error="私信动作执行异常")
            counters["failed"] += 1
    return counters
