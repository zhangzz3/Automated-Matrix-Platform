"""私信（DM）服务：聚合扫描 + 快速回复。

性能设计（对齐阿里山 `douyinDirectMessageController` 的做法）
------------------------------------------------------------
阿里山每条私信不是「新开浏览器 → 打开消息中心 → 找会话」，而是：

1. **一个账号一个常驻消息页**（长生命周期 page），批量发送期间不重开；
2. **复用已打开的对话**：先校验当前打开的是不是目标人（身份比对），
   不是才去点列表行（对应它的 ``active_message_conversation_mismatch`` 等错误码）；
3. **缓存校验结论**：互关/身份查过一次就带 TTL 复用
   （对应它的 ``follow_evidence_expired``）；
4. **批量节流**：条与条之间 min~max 秒随机（``dmMessageIntervalMin/Max``）。

本实现：
- ``SessionManager``：按账号持有 (playwright, browser, context, page)，
  空闲 ``DM_SESSION_IDLE_SECONDS``（默认 600 秒）后关闭；
- 批量接口在同一个 session 内连发，条间随机间隔。
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import random
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse, urlsplit

from fastapi_app.core.logger import logger
from fastapi_app.services import dm_limits, dm_store
from myUtils.dm_result import DmReason, DmResult
from platforms.douyin import dm as dm_page
from platforms.douyin import dm_unread

import os

SESSION_IDLE_SECONDS = int(os.getenv("DM_SESSION_IDLE_SECONDS", "600") or 600)
SESSION_MAX_COUNT = max(1, int(os.getenv("DM_MAX_SESSIONS", "3") or 3))
# 启动时预热的账号数（0 = 不预热）
PREWARM_LIMIT = max(0, int(os.getenv("DM_PREWARM_LIMIT", "0") or 0))

# 互关/可发状态缓存：同一 (账号, 对端) 在 TTL 内不重复判断
_GATE_TTL_SECONDS = int(os.getenv("DM_GATE_TTL_SECONDS", "21600") or 21600)
_GATE_CACHE: Dict[tuple[str, str], tuple[float, str]] = {}


def _gate_cached(account_id: str, peer_key: str) -> Optional[str]:
    item = _GATE_CACHE.get((account_id, peer_key))
    if not item:
        return None
    ts, status = item
    # 阻断状态变化更快（对方可能刚回关/修改隐私），不要缓存 6 小时。
    ttl = min(_GATE_TTL_SECONDS, 900) if status == "blocked" else _GATE_TTL_SECONDS
    if time.time() - ts > ttl:
        _GATE_CACHE.pop((account_id, peer_key), None)
        return None
    return status


def _gate_store(account_id: str, peer_key: str, status: str) -> None:
    _GATE_CACHE[(account_id, peer_key)] = (time.time(), status)


# --------------------------------------------------------------------- helpers
def _preview_hash(peer_key: str, direction: str, content: str) -> str:
    material = f"{peer_key}|{direction}|{content}".encode("utf-8", "ignore")
    return hashlib.sha1(material).hexdigest()[:24]


def _normalize_peer_key(value: str) -> str:
    text = str(value or "")
    for char in ("\u200b", "\u200c", "\u200d", "\ufeff", "\xa0"):
        text = text.replace(char, " ")
    return " ".join(text.split()).strip()


def _storage_state(account: Dict[str, Any]) -> Any:
    from myUtils.cookie_manager import cookie_manager

    state = account.get("cookie") or cookie_manager._read_cookie_file(
        account.get("cookie_file") or account.get("cookieFile") or ""
    )
    if not state:
        raise ValueError("账号 Cookie 不存在或无法读取")
    return state


def _load_account(account_id: str) -> Dict[str, Any]:
    from myUtils.cookie_manager import cookie_manager

    account = cookie_manager.get_account_by_id(str(account_id or "").strip())
    if not account:
        raise ValueError(f"账号不存在: {account_id}")
    return account


def _validate_peer_url(peer_url: str) -> str:
    """只允许抖音主页地址进入带账号 Cookie 的浏览器上下文。"""
    value = str(peer_url or "").strip()
    parsed = urlparse(value)
    if parsed.scheme != "https" or parsed.username or parsed.password:
        raise ValueError("私信目标必须是安全的抖音 HTTPS 地址")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or not (host == "douyin.com" or host.endswith(".douyin.com") or host == "iesdouyin.com" or host.endswith(".iesdouyin.com")):
        raise ValueError("私信目标必须属于 douyin.com 或 iesdouyin.com")
    try:
        if not ipaddress.ip_address(host).is_global:
            raise ValueError("私信目标地址不可使用 IP 或内网地址")
    except ValueError as exc:
        if str(exc).startswith("私信目标地址"):
            raise
    return value


# --------------------------------------------------------------------- session
@dataclass
class DmSession:
    account_id: str
    playwright: Any
    browser: Any
    context: Any
    page: Any
    platform_user_id: str = ""
    last_used: float = field(default_factory=lambda: asyncio.get_event_loop().time())
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closes: int = 0

    async def close(self) -> None:
        for resource in (self.context, self.browser):
            if resource is not None:
                try:
                    await resource.close()
                except Exception:
                    pass
        try:
            await self.playwright.stop()
        except Exception:
            pass


class SessionManager:
    """按账号复用浏览器会话，避免每条私信都重开浏览器。"""

    def __init__(self) -> None:
        self._sessions: Dict[str, DmSession] = {}
        self._guard = asyncio.Lock()
        self._reaper: Optional[asyncio.Task] = None

    async def _build(self, account_id: str) -> DmSession:
        from fastapi_app.api.v1.account_warmup.router import (
            _build_warmup_launch_kwargs,
            _resolve_warmup_network,
        )
        from myUtils.playwright_context_factory import create_context_with_policy
        from utils.playwright_provider import async_playwright

        account = _load_account(account_id)
        storage_state = _storage_state(account)
        network = _resolve_warmup_network("douyin", account_id)
        launch_kwargs = _build_warmup_launch_kwargs()
        if network.get("proxy"):
            launch_kwargs["proxy"] = network["proxy"]
        disable_proxy = network.get("mode") != "bound_proxy"

        playwright = await async_playwright().start()
        browser = context = None
        try:
            browser, context, _fp, _policy = await create_context_with_policy(
                playwright,
                platform="douyin",
                account_id=account_id,
                headless=True,
                storage_state=storage_state,
                force_ephemeral=True,
                allow_shared_browser=True,
                launch_kwargs=launch_kwargs,
                disable_proxy=disable_proxy,
                ignore_policy_proxy=True,
                enable_fingerprint_init_script=False,
                enable_stealth_init_script=False,
                require_fingerprint=True,
            )
            page = await context.new_page()
            if not await dm_page.open_dm_page(page):
                raise RuntimeError("消息中心未打开（可能未登录或页面结构变化）")
            session = DmSession(
                account_id, playwright, browser, context, page,
                platform_user_id=str(account.get("user_id") or ""),
            )
            logger.info(f"[DM] session 建立 account={account_id}")
            return session
        except BaseException:
            for resource in (context, browser):
                if resource is not None:
                    try:
                        await resource.close()
                    except Exception:
                        pass
            try:
                await playwright.stop()
            except Exception:
                pass
            raise

    async def get(self, account_id: str) -> DmSession:
        async with self._guard:
            session = self._sessions.get(account_id)
            if session is not None:
                try:
                    if session.browser.is_connected() and not session.page.is_closed():
                        session.last_used = asyncio.get_event_loop().time()
                        return session
                except Exception:
                    pass
                logger.info(f"[DM] session 失效，重建 account={account_id}")
                await session.close()
                self._sessions.pop(account_id, None)
            if len(self._sessions) >= SESSION_MAX_COUNT:
                candidates = [
                    (key, value)
                    for key, value in self._sessions.items()
                    if not value.lock.locked()
                ]
                if not candidates:
                    raise RuntimeError("私信会话已达到本机上限，当前账号均在使用中")
                evict_id, evict = min(candidates, key=lambda item: item[1].last_used)
                self._sessions.pop(evict_id, None)
                await evict.close()
                logger.info(f"[DM] session 达到上限，回收最久未使用账号={evict_id}")
            session = await self._build(account_id)
            self._sessions[account_id] = session
            self._ensure_reaper()
            return session

    def _ensure_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap_idle())

    async def _reap_idle(self) -> None:
        while True:
            await asyncio.sleep(15)
            now = asyncio.get_event_loop().time()
            stale: List[str] = []
            async with self._guard:
                for account_id, session in list(self._sessions.items()):
                    if session.lock.locked():
                        continue
                    if now - session.last_used > SESSION_IDLE_SECONDS:
                        stale.append(account_id)
                for account_id in stale:
                    session = self._sessions.pop(account_id, None)
                    if session is not None:
                        await session.close()
                        logger.info(f"[DM] session 空闲回收 account={account_id}")
            if not self._sessions:
                return

    async def close_account(self, account_id: str) -> bool:
        async with self._guard:
            session = self._sessions.get(account_id)
            if session is not None and session.lock.locked():
                return False
            session = self._sessions.pop(account_id, None)
        if session is not None:
            await session.close()
        return True

    async def close_all(self) -> None:
        async with self._guard:
            reaper, self._reaper = self._reaper, None
            if reaper is not None:
                reaper.cancel()
            sessions = list(self._sessions.values())
            self._sessions.clear()
        if reaper is not None:
            await asyncio.gather(reaper, return_exceptions=True)
        for session in sessions:
            await session.close()


session_manager = SessionManager()


# ---------------------------------------------------------------------- service
class DmService:
    async def warm(self, account_id: str) -> Dict[str, Any]:
        """预热：进入消息中心页时提前把该账号的会话建好，首条消息就不用等启动。

        不占用账号租约太久（只在建立时检查一次），失败也不抛错——
        预热只是优化，不能影响主流程。
        """
        from fastapi_app.tasks.concurrency_controller import AccountBusy, concurrency_controller

        started = time.time()
        lease = None
        try:
            lease = concurrency_controller.acquire_async(
                platform="douyin", account_id=account_id, task_type="dm_scan", wait=False
            )
            try:
                await lease.__aenter__()
            except AccountBusy as busy:
                lease = None
                return {"warmed": False, "reason": "account_busy", "message": str(busy)}
            session = await session_manager.get(account_id)
            return {
                "warmed": True,
                "account_id": account_id,
                "elapsed_ms": int((time.time() - started) * 1000),
                "idle_seconds": SESSION_IDLE_SECONDS,
                "page": getattr(session.page, "url", ""),
            }
        except Exception as exc:
            logger.warning(f"[DM] 预热失败 account={account_id}: {exc}")
            return {"warmed": False, "reason": "error", "message": "消息中心预热失败，请稍后重试"}
        finally:
            if lease is not None:
                try:
                    await lease.__aexit__(None, None, None)
                except Exception:
                    pass

    async def sync_thread(
        self,
        conversation_id: int,
        *,
        limit: int = 60,
        trigger_automation: bool = False,
        new_preview: Optional[tuple[str, datetime]] = None,
    ) -> Dict[str, Any]:
        """打开会话并同步历史消息（让界面能看到完整对话，而不只是一条预览）。"""
        conversation = dm_store.get_conversation(conversation_id)
        if not conversation:
            return {"success": False, "message": "会话不存在"}

        account_id = str(conversation["account_id"])
        peer_key = str(conversation["peer_key"])
        from fastapi_app.tasks.concurrency_controller import AccountBusy, concurrency_controller

        lease = None
        try:
            lease = concurrency_controller.acquire_async(
                platform="douyin", account_id=account_id, task_type="dm_scan", wait=False
            )
            try:
                await lease.__aenter__()
            except AccountBusy as busy:
                lease = None
                return {"success": False, "skipped": True, "message": str(busy)}

            try:
                session = await session_manager.get(account_id)
            except Exception as exc:
                logger.warning(f'[DM] 同步会话失败（会话不可用）: {exc}')
                return {'success': False, 'message': '消息中心暂时不可用，请稍后重试'}
            async with session.lock:
                reused = await dm_page.active_peer_matches(session.page, peer_key)
                # 复用打开会话时收到的响应；不另发平台请求。
                im_bodies: Dict[str, List[bytes]] = {"messages": [], "reads": []}
                pending: set = set()

                async def _grab(response: Any) -> None:
                    try:
                        url = urlsplit(response.url)
                        if url.scheme != "https" or url.netloc != "imapi.douyin.com":
                            return
                        if url.path == "/v1/message/get_by_conversation":
                            key = "messages"
                        elif url.path == "/v1/conversation/batch_get_conversation_participants_readindex":
                            key = "reads"
                        else:
                            return
                        if response.status != 200:
                            return
                        body = await asyncio.wait_for(response.body(), timeout=1.0)
                    except Exception:
                        return
                    if len(body) <= 2 * 1024 * 1024 and len(im_bodies[key]) < 8:
                        im_bodies[key].append(body)

                def _on_response(response: Any) -> None:
                    if len(pending) >= 16:
                        return
                    task = asyncio.create_task(_grab(response))
                    pending.add(task)
                    task.add_done_callback(pending.discard)

                session.page.on("response", _on_response)
                try:
                    chat = None
                    if trigger_automation and peer_key.startswith("avatar:"):
                        chat = await dm_page.verify_avatar_chat(session.page, candidate_key=peer_key)
                        if chat is None:
                            return {"success": False, "message": "无法确认该会话的用户身份"}
                    elif not reused and not await dm_page.open_conversation(
                        session.page,
                        peer_key=peer_key,
                    ):
                        return {"success": False, "message": "无法确认该会话的用户身份"}
                    messages = await dm_page.read_thread(session.page, limit=limit)
                    session.last_used = asyncio.get_event_loop().time()
                    if pending:
                        await asyncio.wait(pending.copy(), timeout=0.5)
                    matches = await chat.matches() if chat else await dm_page.active_peer_matches(session.page, peer_key)
                    if not matches:
                        return {"success": False, "message": "同步时会话身份发生变化"}
                finally:
                    try:
                        session.page.remove_listener("response", _on_response)
                    except Exception:
                        pass
                    tasks = pending.copy()
                    for task in tasks:
                        task.cancel()
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)

            scoped = self._scoped_im_messages(
                im_bodies["messages"],
                account_user_id=session.platform_user_id,
                peer_key=peer_key,
            )
            self._attach_sent_times(messages, scoped, account_user_id=session.platform_user_id)
            unread_precise = self._precise_unread(
                im_bodies["reads"], scoped, account_user_id=session.platform_user_id,
                fallback_read_ts=lambda key: dm_store.get_last_read_ts(conversation_id, key),
            )

            written = dm_store.ingest_messages(conversation_id, account_id, peer_key, messages)
            automation = {"events": 0, "jobs": 0, "leads": 0}
            if trigger_automation and messages:
                # 只在后台监控路径触发自动化；用户手动打开历史会话不会重放旧消息。
                from fastapi_app.services.interaction_service import process_dm_messages

                automation = process_dm_messages(
                    account_id=account_id,
                    conversation_id=conversation_id,
                    peer_key=chat.peer_key if chat else peer_key,
                    nickname=str(conversation.get("peer_nickname") or ""),
                    messages=messages,
                    new_preview=new_preview,
                )
            # 空结果通常意味着页面尚未渲染或选择器失效，不能把未读误清掉。
            read_confirmed = bool(messages)
            if read_confirmed and unread_precise:
                # 记下已读位置（只前进），下次没有 readindex 时也能算准
                dm_store.set_last_read_ts(
                    conversation_id, unread_precise["max_ts"], unread_precise["conversation_id"]
                )
            if read_confirmed:
                dm_store.mark_read(conversation_id)
            return {
                "success": True,
                "conversation_id": conversation_id,
                "read": len(messages),
                "written": written,
                "read_confirmed": read_confirmed,
                "reused_conversation": reused,
                "unread_precise": (unread_precise or {}).get("unread"),
                "unread_source": (unread_precise or {}).get("source", "dom"),
                "automation": automation,
                "message": "未读取到消息，未清除未读状态" if not read_confirmed else "",
            }
        finally:
            if lease is not None:
                try:
                    await lease.__aexit__(None, None, None)
                except Exception:
                    pass

    @staticmethod
    def _scoped_im_messages(
        bodies: List[bytes], *, account_user_id: str, peer_key: str,
    ) -> Optional[tuple[str, Dict[int, Dict[str, Any]]]]:
        """Bind captured messages to one unambiguous platform conversation."""
        peer_id = peer_key.removeprefix("id:")
        if not peer_key.startswith("id:") or not peer_id.isascii() or not peer_id.isdecimal():
            return None
        if not account_user_id.isascii() or not account_user_id.isdecimal() or account_user_id == peer_id:
            return None
        messages: List[Dict[str, Any]] = []
        for body in bodies:
            try:
                messages.extend(dm_unread.extract_messages(body))
            except ValueError:
                continue
        candidates = {f"0:1:{account_user_id}:{peer_id}", f"0:1:{peer_id}:{account_user_id}"}
        matching = {m["conversation_id"] for m in messages if m["conversation_id"] in candidates}
        if len(matching) != 1:
            return None
        conv_id = next(iter(matching))
        my_uid, peer_uid = int(account_user_id), int(peer_id)
        scoped_by_id: Dict[int, Dict[str, Any]] = {}
        for message in messages:
            if message["conversation_id"] != conv_id:
                continue
            msg_id, timestamp, sender = (message[k] for k in ("message_id", "timestamp", "sender_uid"))
            if msg_id <= 0 or timestamp <= 0 or sender not in {my_uid, peer_uid}:
                return None
            if msg_id in scoped_by_id and scoped_by_id[msg_id] != message:
                return None
            scoped_by_id[msg_id] = message
        return conv_id, scoped_by_id

    @staticmethod
    def _attach_sent_times(
        bubbles: List[Dict[str, Any]], scoped: Optional[tuple[str, Dict[int, Dict[str, Any]]]],
        *, account_user_id: str,
    ) -> None:
        """Use a unique message-ID + direction match, else the bubble's own timestamp."""
        im_messages = scoped[1] if scoped else {}
        id_counts = Counter(bubble.get("platform_message_id") for bubble in bubbles)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        # Reject wrong units/protocol fields rather than displaying implausible dates.
        earliest = datetime(2000, 1, 1, tzinfo=timezone.utc)
        latest = datetime.now(timezone.utc) + timedelta(days=1)
        for bubble in bubbles:
            sent_at = None
            mid = str(bubble.get("platform_message_id") or "")
            if mid and id_counts[mid] != 1:
                bubble["sent_at"] = None
                continue
            if mid.isascii() and mid.isdecimal() and len(mid) <= 20:
                record = im_messages.get(int(mid))
                if record and str(record["message_id"]) == mid:
                    direction = "out" if str(record["sender_uid"]) == account_user_id else "in"
                    if bubble.get("direction") == direction:
                        try:
                            sent_at = epoch + timedelta(microseconds=record["timestamp"])
                        except OverflowError:
                            pass
                        if sent_at is not None and not earliest <= sent_at <= latest:
                            sent_at = None
            if sent_at is None:
                try:
                    raw = str(bubble.get("sent_at") or "")
                    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    if parsed.utcoffset() is not None:
                        sent_at = parsed.astimezone(timezone.utc)
                except (ValueError, OverflowError):
                    pass
            bubble["sent_at"] = sent_at.isoformat() if sent_at is not None and earliest <= sent_at <= latest else None

    @staticmethod
    def _precise_unread(
        bodies: List[bytes], scoped: Optional[tuple[str, Dict[int, Dict[str, Any]]]], *,
        account_user_id: str, fallback_read_ts: Callable[[str], int],
    ) -> Optional[Dict[str, Any]]:
        if scoped is None:
            return None
        conv_id, scoped_by_id = scoped
        messages = list(scoped_by_id.values())
        my_uid = int(account_user_id)

        read_positions: set[int] = set()
        for body in bodies:
            try:
                by_user = dm_unread.extract_read_indexes(body).get(conv_id, {})
                if my_uid in by_user:
                    read_positions.add(by_user[my_uid])
            except Exception:
                continue

        if len(read_positions) > 1:
            return None

        source = "readindex" if read_positions else "stored"
        read_ts = next(iter(read_positions)) if read_positions else fallback_read_ts(conv_id)
        max_ts = max(m["timestamp"] for m in messages)
        if source == "stored" and read_ts <= 0:
            # 还没有任何已读位置：本次先把读位置种下来，下次就能算未读
            return {
                "conversation_id": conv_id,
                "unread": None,
                "messages": len(messages),
                "read_ts": 0,
                "max_ts": max_ts,
                "source": "seed",
            }

        per = dm_unread.compute_unread(messages, {my_uid: read_ts}, my_uid)
        return {
            "conversation_id": conv_id,
            "unread": int(per.get(conv_id, 0)),
            "messages": len(messages),
            "read_ts": read_ts,
            "max_ts": max_ts,
            "source": source,
        }

    async def scan_account(
        self, account_id: str, *, limit: int = 30, light: bool = False,
        should_ingest: Optional[Callable[[List[Dict[str, Any]]], bool]] = None,
    ) -> Dict[str, Any]:
        """扫描会话列表。

        ``light=True``：轮询模式——不重新加载页面、不分页、强制 scan_complete=False，
        只更新可见会话，绝不删除本地历史。
        """
        from fastapi_app.tasks.concurrency_controller import AccountBusy, ConcurrencyLimitException, concurrency_controller

        lease = None
        try:
            lease = concurrency_controller.acquire_async(
                platform="douyin", account_id=account_id, task_type="dm_scan", wait=False
            )
            try:
                await lease.__aenter__()
            except AccountBusy as busy:
                lease = None
                return {"success": False, "skipped": True, "message": str(busy)}

            try:
                session = await session_manager.get(account_id)
            except Exception as exc:
                logger.warning(f'[DM] 扫描失败（会话不可用）: {exc}')
                return {'success': False, 'message': '消息中心暂时不可用，请稍后重试'}
            async with session.lock:
                opened = (
                    await dm_page.dm_page_is_ready(session.page)
                    if light
                    else await dm_page.open_dm_page(session.page)
                )
                if not opened:
                    return {
                        "success": False,
                        "skipped": False,
                        "reason": "page_not_opened",
                        "message": "消息中心未打开，未更新本地会话数据",
                    }
                if light:
                    # 轮询模式：一次 evaluate 读全部可见行（每行一次往返太慢）
                    conversations = await dm_page.read_rows_bulk(session.page, limit=limit)
                else:
                    conversations = await dm_page.read_conversations(session.page, limit=limit)
                # 分页读取：只有明确到底时才允许清理本地旧会话
                paginated = None
                try:
                    if light:
                        # 轮询只读当前可见行，滚动分页留给手动全量扫描
                        paginated = None
                    else:
                        paginated = await dm_page.read_conversations_paged(
                            session.page, limit=max(limit, 120)
                        )
                except Exception as exc:
                    logger.warning(f"[DM] 分页读取失败，保持 scan_complete=False: {exc}")
                    paginated = None
                if paginated and paginated.get("items"):
                    if paginated.get("complete"):
                        conversations = paginated["items"]
                    else:
                        # 分页中途失败时合并首屏，避免用部分结果覆盖已经读到的会话。
                        merged = {str(item.get("peer_key") or ""): item for item in conversations}
                        merged.update({str(item.get("peer_key") or ""): item for item in paginated["items"]})
                        conversations = [item for item in merged.values() if item.get("peer_key")]
                if not conversations:
                    return {
                        "success": True,
                        "account_id": account_id,
                        "conversations": 0,
                        "saved": 0,
                        "unread_total": dm_store.count_unread(account_id),
                        "scan_complete": False,
                        "changed": False,
                        "message": "消息中心已打开，但暂未读取到会话，已保留本地数据",
                    }
                # 扫描不再清零未读：未读只由「打开会话 / 历史同步 / 发送成功」清除
                normalized = []
                for item in conversations:
                    peer_key = _normalize_peer_key(item.get("peer_key", ""))
                    if not peer_key:
                        continue
                    normalized.append(
                        {
                            "peer_key": peer_key,
                            "peer_nickname": item.get("peer_nickname", ""),
                            "preview": item.get("preview", ""),
                            "unread_count": int(item.get("unread_count") or 0),
                        }
                    )
                changed = bool(normalized) and (should_ingest is None or should_ingest(normalized))
                # Reaching the end of a virtualized DOM list is not proof of
                # remote deletion. Both scan modes preserve unseen local history.
                saved = dm_store.bulk_ingest_conversations(account_id, normalized) if changed else 0
            logger.info(
                f"[DM] 账号 {account_id} 扫描完成: {len(conversations)} 个会话, 入库 {saved}, "
                f"changed={changed}"
            )
            return {
                "success": True,
                "account_id": account_id,
                "conversations": len(conversations),
                "saved": saved,
                "unread_total": dm_store.count_unread(account_id),
                "scan_complete": False,
                "changed": changed,
            }
        except ConcurrencyLimitException as exc:
            return {"success": False, "skipped": True, "message": str(exc)}
        finally:
            if lease is not None:
                try:
                    await lease.__aexit__(None, None, None)
                except Exception:
                    pass

    async def reply(
        self, conversation_id: int, content: str, *, dry_run: bool = False, expected_peer: str = "",
    ) -> DmResult:
        conversation = dm_store.get_conversation(conversation_id)
        if not conversation:
            return DmResult.failed(DmReason.TARGET_GONE, "会话不存在")
        return await self._send_in_conversation(
            conversation, content, dry_run=dry_run, expected_peer=expected_peer,
        )

    async def reply_batch(
        self,
        conversation_id: int,
        contents: List[str],
        *,
        min_interval: float = 1.5,
        max_interval: float = 3.5,
    ) -> Dict[str, Any]:
        """同一会话连发多条：复用 session 与已打开的对话，条间随机间隔。"""
        conversation = dm_store.get_conversation(conversation_id)
        if not conversation:
            return {"success": False, "message": "会话不存在"}
        results: List[Dict[str, Any]] = []
        stop_reason = ""
        for index, content in enumerate(contents):
            if index:
                await asyncio.sleep(random.uniform(min_interval, max(min_interval, max_interval)))
            result = await self._send_in_conversation(conversation, content, sent_in_round=len(results))
            results.append({"content": content, **result.as_dict()})
            if result.status.value in {"blocked", "failed"}:
                stop_reason = result.reason.value if result.reason else result.status.value
                break
        sent = len([item for item in results if item["status"] == "sent"])
        return {
            "success": True,
            "results": results,
            "sent": sent,
            "attempted": len(results),
            "stop_reason": stop_reason,
            "stop_hint": f"已停止：{stop_reason}" if stop_reason else "",
            "limits": dm_limits.snapshot(str(conversation["account_id"])),
        }

    async def send_to_peer(self, account_id: str, peer_url: str, content: str) -> DmResult:
        try:
            peer_url = _validate_peer_url(peer_url)
        except ValueError as exc:
            return DmResult.failed(DmReason.TARGET_GONE, str(exc))
        peer_key = f"url:{urlsplit(peer_url).path.rstrip('/')}"
        task_id = dm_store.create_task(account_id, peer_key, content)
        from fastapi_app.tasks.concurrency_controller import (
            AccountBusy,
            ConcurrencyLimitException,
            concurrency_controller,
        )

        lease = None
        try:
            lease = concurrency_controller.acquire_async(
                platform="douyin", account_id=account_id, task_type="dm_send", wait=False
            )
            try:
                await lease.__aenter__()
            except AccountBusy as busy:
                lease = None
                dm_store.finish_task(task_id, "blocked", reason="account_busy", detail=str(busy))
                return DmResult.blocked(DmReason.ACCOUNT_RESTRICTED, str(busy))

            session = await session_manager.get(account_id)
            async with session.lock:
                result = await dm_page.send_dm_on_profile(session.page, peer_url, content)
            dm_store.finish_task(
                task_id,
                result.status.value,
                reason=result.reason.value if result.reason else "",
                detail=result.detail,
                meta=result.meta,
            )
            if result.status.value == "sent":
                conversation_id = dm_store.upsert_conversation(account_id, peer_key)
                dm_store.add_message(
                    conversation_id,
                    account_id,
                    peer_key,
                    "out",
                    content,
                    preview_hash=_preview_hash(peer_key, "out", content),
                )
            return result
        except ConcurrencyLimitException as exc:
            dm_store.finish_task(task_id, "blocked", reason="concurrency", detail=str(exc))
            return DmResult.blocked(DmReason.ACCOUNT_RESTRICTED, str(exc))
        except Exception as exc:
            logger.exception(f"[DM] 主页私信失败 account={account_id} peer={peer_key}")
            dm_store.finish_task(task_id, "failed", reason=DmReason.PAGE_ERROR.value, detail="私信页面执行失败")
            return DmResult.failed(DmReason.PAGE_ERROR, "私信页面执行失败")
        finally:
            if lease is not None:
                try:
                    await lease.__aexit__(None, None, None)
                except Exception:
                    pass

    # ------------------------------------------------------------------ core
    async def _send_in_conversation(
        self,
        conversation: Dict[str, Any],
        content: str,
        *,
        dry_run: bool = False,
        sent_in_round: int = 0,
        expected_peer: str = "",
    ) -> DmResult:
        account_id = str(conversation["account_id"])
        peer_key = str(conversation["peer_key"])
        verify_avatar = bool(expected_peer.startswith("url:/user/") and peer_key.startswith("avatar:"))
        if expected_peer and expected_peer != peer_key and not verify_avatar:
            return DmResult.failed(DmReason.IDENTITY_MISMATCH, "任务收件人与会话不一致")

        # 发送前额度检查（当日上限 / 本轮上限 / 最小间隔）
        if not dry_run:
            block = dm_limits.check(account_id, sent_in_round=sent_in_round)
            if block is not None:
                reason = {
                    "daily_limit": DmReason.DAILY_LIMIT,
                    "round_limit": DmReason.ROUND_LIMIT,
                    "min_interval": DmReason.ACCOUNT_RESTRICTED,
                }.get(str(block.get("reason")), DmReason.ACCOUNT_RESTRICTED)
                logger.info(f"[DM] 额度阻断 account={account_id} reason={block}")
                return DmResult.blocked(reason, block.get("message", ""), **block)

        # 互关/可发状态：先看缓存，再读页面（只在明确不可发时阻断）
        if not dry_run:
            cached = _gate_cached(account_id, peer_key)
            if cached == "blocked":
                return DmResult.blocked(DmReason.NOT_MUTUAL, "缓存：对方不可私信（互关不满足）")

        task_id = 0 if dry_run else dm_store.create_task(account_id, peer_key, content, conversation_id=int(conversation["id"]))

        from fastapi_app.tasks.concurrency_controller import (
            AccountBusy,
            ConcurrencyLimitException,
            concurrency_controller,
        )

        lease = None
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            lease = concurrency_controller.acquire_async(
                platform="douyin", account_id=account_id, task_type="dm_send", wait=False
            )
            try:
                await lease.__aenter__()
            except AccountBusy as busy:
                lease = None
                if task_id:
                    dm_store.finish_task(task_id, "blocked", reason="account_busy", detail=str(busy))
                return DmResult.blocked(DmReason.ACCOUNT_RESTRICTED, str(busy))

            session = await session_manager.get(account_id)
            opened_at = loop.time()
            async with session.lock:
                chat = None
                reused = await dm_page.active_peer_matches(session.page, peer_key)
                if verify_avatar:
                    chat = await dm_page.verify_avatar_chat(
                        session.page, candidate_key=peer_key, expected_peer=expected_peer,
                    )
                if not reused and chat is None:
                    if verify_avatar or not await dm_page.open_conversation(
                        session.page,
                        peer_key=peer_key,
                    ):
                        if task_id:
                            dm_store.finish_task(task_id, "failed", reason=DmReason.IDENTITY_MISMATCH.value)
                        return DmResult.failed(
                            DmReason.IDENTITY_MISMATCH, "无法确认收件人，请重新扫描或在平台内核对"
                        )
                selected_at = loop.time()

                if dry_run:
                    return DmResult.sent(
                        "dry_run",
                        session_wait_ms=int((opened_at - started) * 1000),
                        open_ms=int((selected_at - opened_at) * 1000),
                        reused=reused,
                    )

                # 互关/可发状态：复用缓存，只在明确不可发时阻断（不确定就继续发）
                gate = _gate_cached(account_id, peer_key)
                if gate is None:
                    gate = await dm_page.read_follow_gate(session.page)
                    _gate_store(account_id, peer_key, gate)
                if gate == "blocked":
                    if task_id:
                        dm_store.finish_task(
                            task_id, "blocked", reason=DmReason.NOT_MUTUAL.value,
                            detail="页面提示对方不可私信（互关不满足/隐私限制）",
                        )
                    return DmResult.blocked(DmReason.NOT_MUTUAL, "页面提示对方不可私信")

                if chat:
                    result = await dm_page.send_in_verified_chat(session.page, content, chat)
                else:
                    result = await dm_page.send_in_opened_conversation(
                        session.page, content, peer_key=peer_key,
                    )
                session.last_used = loop.time()

            dm_store.finish_task(
                task_id,
                result.status.value,
                reason=result.reason.value if result.reason else "",
                detail=result.detail,
                meta={
                    **result.meta,
                    "reused_conversation": reused,
                    "elapsed_ms": int((loop.time() - started) * 1000),
                    "gate": _gate_cached(account_id, peer_key),
                },
            )
            if result.status.value == "sent":
                dm_store.add_message(
                    int(conversation["id"]),
                    account_id,
                    peer_key,
                    "out",
                    content,
                    preview_hash=_preview_hash(peer_key, "out", content),
                )
                dm_store.mark_read(int(conversation["id"]))
                dm_limits.bump(account_id)
                dm_limits.mark_send(account_id)
            elif result.status.value == "uncertain":
                # A dispatch may have reached the platform. Retain the task
                # result, avoid a fabricated chat message and apply cooldown.
                dm_limits.mark_send(account_id)
            return result
        except ConcurrencyLimitException as exc:
            if task_id:
                dm_store.finish_task(task_id, "blocked", reason="concurrency", detail=str(exc))
            return DmResult.blocked(DmReason.ACCOUNT_RESTRICTED, str(exc))
        except ValueError as exc:
            if task_id:
                dm_store.finish_task(task_id, "failed", reason=DmReason.TARGET_GONE.value, detail=str(exc))
            return DmResult.failed(DmReason.TARGET_GONE, str(exc))
        except Exception as exc:
            logger.exception(f"[DM] 会话私信失败 account={account_id} peer={peer_key}")
            if task_id:
                detail = f"私信页面执行失败: {str(exc)[:240]}"
                dm_store.finish_task(task_id, "failed", reason=DmReason.PAGE_ERROR.value, detail=detail)
            return DmResult.failed(
                DmReason.PAGE_ERROR,
                f"私信页面执行失败: {str(exc)[:240]}",
                page_url=str(getattr(getattr(session_manager._sessions.get(account_id), "page", None), "url", "") or ""),
            )
        finally:
            if lease is not None:
                try:
                    await lease.__aexit__(None, None, None)
                except Exception:
                    pass


dm_service = DmService()
