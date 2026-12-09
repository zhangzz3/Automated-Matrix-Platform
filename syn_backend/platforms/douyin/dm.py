"""抖音私信（Web 版）页面操作。

设计参考对阿里山私信模块的逆向：
- 入口三条：主页私信、消息中心会话、会话内回复
- 发送前必须校验「会话身份」是否与目标一致（防串号）
- 发送后必须确认气泡出现；看不到回执 → ``uncertain``
- 平台提示文案要分类（互关/隐私/限流/验证）

注意
----
抖音前端 DOM 会变。这里所有选择器都走「多候选 + 可覆盖」：
环境变量 ``SYNAPSE_DOUYIN_DM_SELECTORS`` 可传 JSON 覆盖任意一组选择器，
避免改代码。首次在真机使用时请先跑 ``scripts/verify_dm_dom.py`` 校准。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import os
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlsplit

from loguru import logger

from myUtils.dm_result import DmReason, DmResult

DEFAULT_DM_URLS = (
    "https://www.douyin.com/chat",
    "https://www.douyin.com/messages",
    "https://www.douyin.com/",
)

DEFAULT_SELECTORS: Dict[str, List[str]] = {
    # 会话列表
    "conversation_list": [
        '[data-e2e="conversation-list"]',
        '[class*="conversation-list"]',
        '[class*="conversationList"]',
        '[class*="session-list"]',
        '[class*="chat-list"]',
    ],
    "conversation_row": [
        '[data-e2e="conversation-item"]',
        '[class*="conversation-item"]',
        '[class*="conversationItem"]',
        '[class*="session-item"]',
        'li[class*="conversation"]',
    ],
    "conversation_unread": [
        '[class*="unread"]',
        '[class*="badge"]',
        '[class*="count"]',
    ],
    # 会话详情
    "chat_panel": [
        '[data-e2e="chat-panel"]',
        '[class*="chat-panel"]',
        '[class*="chatContent"]',
        '[class*="conversation-detail"]',
    ],
    "chat_title": [
        '[class*="chat-title"]',
        '[class*="conversation-title"]',
        '[class*="header"] [class*="name"]',
        '[class*="nickname"]',
    ],
    "message_bubble": [
        # 实测命中（scripts/verify_dm_dom.py）：会话面板内 13 条可见
        '[class*="message"] [class*="content"]',
        '[class*="bubble"]',
        '[data-e2e="chat-message"]',
        '[class*="message-item"]',
        '[class*="messageItem"]',
        '[class*="chat-item"]',
    ],
    "message_input": [
        'div[contenteditable="true"]',
        'textarea[placeholder*="消息"]',
        '[class*="chat-input"] [contenteditable="true"]',
        '[class*="editor"] [contenteditable="true"]',
    ],
    "send_button": [
        '[data-e2e="chat-send"]',
        'button:has-text("发送")',
        '[class*="send-btn"]',
        '[class*="sendButton"]',
    ],
    # 主页私信入口
    "profile_dm_button": [
        '[data-e2e="user-dm"]',
        'button:has-text("私信"):visible',
        '[class*="private-message"]',
        '[class*="message-btn"]',
    ],
    # 提示文案
    "hint_text": [
        '[class*="toast"]',
        '[class*="Toast"]',
        '[class*="tips"]',
        '[class*="error"]',
        '[role="alert"]',
    ],
}

_ENV_SELECTORS = "SYNAPSE_DOUYIN_DM_SELECTORS"
_SEND_TIMEOUT_MS = 12000
_OPEN_TIMEOUT_MS = 15000


def _profile_identity(href: str) -> str:
    """Use the profile path as identity across relative and absolute Douyin links."""
    try:
        parsed = urlsplit(href.strip())
    except ValueError:
        return ""
    if parsed.username or parsed.password or (parsed.scheme and parsed.scheme != "https"):
        return ""
    if parsed.netloc and parsed.hostname not in {"www.douyin.com", "douyin.com"}:
        return ""
    match = re.fullmatch(r"/user/([A-Za-z0-9_-]+)/?", parsed.path)
    return f"url:/user/{match[1]}" if match else ""


def _selection_peer_key(value: str) -> str:
    value = str(value or "").strip()
    return _profile_identity(value[4:]) if value.startswith("url:") else value


def _stable_peer_key(value: str) -> bool:
    return bool(
        re.fullmatch(r"id:[A-Za-z0-9_-]+", value)
        or value.startswith("url:/user/")
    )


def _peer_keys(fields: Dict[str, Any]) -> List[str]:
    keys = [
        f"id:{value}"
        for name in ("secUid", "userId")
        if re.fullmatch(r"[A-Za-z0-9_-]+", value := str(fields.get(name) or "").strip())
    ]
    profile = _profile_identity(str(fields.get("href") or ""))
    return [*keys, profile] if profile else keys


def selectors() -> Dict[str, List[str]]:
    """返回最终选择器表（环境变量可覆盖任意组）。"""
    merged = {key: list(value) for key, value in DEFAULT_SELECTORS.items()}
    raw = os.getenv(_ENV_SELECTORS, "").strip()
    if raw:
        try:
            override = json.loads(raw)
            if isinstance(override, dict):
                for key, value in override.items():
                    if isinstance(value, str):
                        merged[key] = [value]
                    elif isinstance(value, list) and value:
                        merged[key] = [str(v) for v in value]
        except Exception as exc:
            logger.warning(f"[DM] {_ENV_SELECTORS} 解析失败: {exc}")
    return merged


async def _first_visible(page, group: str, timeout_ms: int = 3000):
    """在候选选择器里找第一个可见元素。"""
    sel = selectors().get(group, [])
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    while True:
        for candidate in sel:
            try:
                locator = page.locator(candidate).first
                if await locator.count() and await locator.is_visible():
                    return locator
            except Exception:
                continue
        if asyncio.get_running_loop().time() >= deadline:
            return None
        await asyncio.sleep(0.25)


async def _all_visible(page, group: str) -> List[Any]:
    for candidate in selectors().get(group, []):
        try:
            locator = page.locator(candidate)
            count = await locator.count()
            if count:
                visible = []
                for index in range(min(count, 80)):
                    item = locator.nth(index)
                    try:
                        if await item.is_visible():
                            visible.append(item)
                    except AttributeError:
                        visible.append(item)
                    except Exception:
                        continue
                if visible:
                    return visible
        except Exception:
            continue
    return []


def _parse_unread(text: str) -> int:
    match = re.search(r"(\d+)", text or "")
    if not match:
        return 0
    try:
        return int(match.group(1))
    except Exception:
        return 0


_TIME_PATTERNS = (
    re.compile(r"^\d{1,2}:\d{2}$"),
    re.compile(r"^(昨天|前天|今天)\s*\d{0,2}:?\d{0,2}$"),
    re.compile(r"^\d+\s*(分钟前|小时前|天前|周前|\u6708\u524d)$"),
    re.compile(r"^\d{2,4}[-/]\d{1,2}[-/]\d{1,2}$"),
    re.compile(r"^\d{1,2}\u6708\d{1,2}\u65e5$"),
)


def _looks_like_time(line: str) -> bool:
    text = (line or "").strip()
    if not text:
        return True
    return any(pattern.match(text) for pattern in _TIME_PATTERNS)


async def _read_row_fields(row: Any, raw_text: str) -> Dict[str, Any]:
    """按真实 DOM 结构读取会话行的 昵称 / 预览 / 未读。

    实测结构（`scripts/verify_dm_row.py`）：
    - 昵称：``[class*="ConversationItemtitle"]``
    - 预览：``[class*="ConversationItemHinttextBox"]``（<pre>）
    - 时间：``[class*="timeStr"]``
    - 行里的纯数字（如 827）是**连续聊天天数**，不是未读，必须排除。
    """
    async def first_text(candidates: List[str]) -> str:
        for selector in candidates:
            try:
                locator = row.locator(selector).first
                if await locator.count():
                    value = (await locator.inner_text() or "").strip()
                    if value:
                        return value
            except Exception:
                continue
        return ""

    nickname = await first_text(
        [
            '[class*="ConversationItemtitle"]:not([class*="Wrapper"])',
            'div[class*="Itemtitle"]:not([class*="Wrapper"])',
        ]
    )
    # 兜底：万一命中的是包裹层，取第一行
    if "\n" in nickname:
        nickname = nickname.splitlines()[0].strip()
    preview = await first_text(
        [
            '[class*="ConversationItemHinttextBox"]',
            '[class*="ConversationItemDesc"] pre',
            '[class*="Desc"] pre',
        ]
    )
    if "\n" in preview:
        preview = preview.splitlines()[-1].strip()
    unread_text = await first_text(
        ['[class*="unread"]', '[class*="Unread"]', '[class*="badge"]', '[class*="Badge"]']
    )

    if not nickname and not preview:
        parsed = _split_row_text(raw_text)
        return {
            "nickname": parsed["nickname"],
            "preview": parsed["preview"],
            "unread": _parse_unread(parsed["unread"]) if parsed["unread"] else 0,
        }
    return {
        "nickname": nickname[:60],
        "preview": preview[:120],
        "unread": _parse_unread(unread_text) if unread_text else 0,
    }


async def _row_peer_key(row: Any, fallback: str) -> str:
    """优先读取会话行上的稳定用户标识。

    某些页面版本不会把用户 ID 或主页链接挂在会话行上，但会保留头像地址。
    头像地址作为最后一个稳定性较好的降级键，避免仅凭昵称改名后拆分会话。
    """
    for attribute in ("data-sec-uid", "data-user-id", "data-userid"):
        try:
            value = (await row.get_attribute(attribute) or "").strip()
        except Exception:
            value = ""
        if value:
            keys = _peer_keys({"userId": value})
            if keys:
                return keys[0]
    try:
        hrefs = row.locator("a[href]")
        count = await hrefs.count()
        for index in range(min(count, 5)):
            href = (await hrefs.nth(index).get_attribute("href") or "").strip()
            profile = _profile_identity(href)
            if profile:
                return f"url:{href.split('?', 1)[0].rstrip('/')}"
    except Exception:
        pass
    avatar_key = await _row_avatar_key(row)
    if avatar_key:
        return avatar_key
    # 保留旧版本的昵称键格式，避免升级后为同一会话生成第二条历史记录。
    return fallback


async def _row_avatar_key(row: Any) -> str:
    """读取头像降级键；用于兼容旧记录从头像键迁移到用户 ID 的场景。"""
    try:
        image = row.locator("img").first
        if await image.count():
            return _avatar_identity(await image.get_attribute("src") or "")
    except Exception:
        pass
    return ""


def _avatar_identity(source: str) -> str:
    source = source.strip().split("?", 1)[0].split("#", 1)[0]
    if not source or source.startswith("data:"):
        return ""
    digest = hashlib.sha1(source.encode("utf-8", "ignore")).hexdigest()[:20]
    return f"avatar:{digest}"


def _split_row_text(raw: str) -> Dict[str, str]:
    """把会话行的多行文本拆成 昵称 / 预览 / 未读。

    抖音会话行的行序不固定（昵称、时间、预览、未读角标混在一起）。
    关键坑：**消息正文本身可能就是纯数字**（实测有 "435"、"173"），
    所以不能把所有纯数字都当未读。规则：
    - 先剔除时间戳；
    - 只有「位于末尾、且位数 ≤3」的数字才当未读角标（抖音显示 99+）；
    - 其余行里最长的一行当预览。
    """
    lines = [line.strip() for line in (raw or "").splitlines() if line.strip()]
    if not lines:
        return {"nickname": "", "preview": "", "unread": ""}
    nickname = lines[0]
    rest = [line for line in lines[1:] if not _looks_like_time(line)]

    unread = ""
    if len(rest) >= 2 and rest[-1].isdigit() and len(rest[-1]) <= 3:
        unread = rest[-1]
        rest = rest[:-1]

    if rest:
        preview = max(rest, key=len)
    else:
        preview = ""
    if not nickname and preview:
        nickname = preview
    return {"nickname": nickname[:60], "preview": preview[:120], "unread": unread}


async def open_dm_page(page) -> bool:
    """打开消息中心。

    性能要点（实测）：
    - 会话行 ``[data-e2e="conversation-item"]`` 是最可靠的信号，**先查它**；
    - 之前的实现先等 ``conversation_list`` 容器（该选择器在真实页面不命中），
      每次冷启动白等 12 秒才回退到行，实测 13.5 秒。
    """
    urls = list(DEFAULT_DM_URLS)
    env_url = os.getenv("SYNAPSE_DOUYIN_DM_URL", "").strip()
    if env_url:
        urls.insert(0, env_url)

    row_selectors = selectors().get("conversation_row", [])

    async def _rows_present() -> bool:
        for selector in row_selectors:
            try:
                if await page.locator(selector).count():
                    return True
            except Exception:
                continue
        return False

    async def _ready(timeout_ms: int) -> bool:
        if await _rows_present():
            return True
        # 只等最可靠的那个选择器，避免为多个不命中的候选各等满超时
        try:
            await page.wait_for_selector(
                '[data-e2e="conversation-item"]', state="visible", timeout=timeout_ms
            )
            return True
        except Exception:
            pass
        return await _rows_present()

    for url in urls:
        try:
            await page.goto(url, timeout=_OPEN_TIMEOUT_MS, wait_until="domcontentloaded")
        except Exception as exc:
            logger.debug(f"[DM] 打开 {url} 失败: {exc}")
            continue
        if await _ready(6000):
            logger.info(f"[DM] 消息中心已打开: {url}")
            return True
        try:
            await page.reload(timeout=_OPEN_TIMEOUT_MS, wait_until="domcontentloaded")
        except Exception as exc:
            logger.debug(f"[DM] 重载 {url} 失败: {exc}")
            continue
        if await _ready(4000):
            logger.info(f"[DM] 重载后消息中心已打开: {url}")
            return True

    logger.warning("[DM] 未找到会话列表，可能未登录或选择器需校准")
    return False

async def dm_page_is_ready(page) -> bool:
    """Check an existing chat page without reopening it."""
    try:
        if urlsplit(page.url).path.rstrip("/") in {"/chat", "/messages"}:
            for selector in selectors().get("conversation_row", []):
                try:
                    if await page.locator(selector).count():
                        return True
                except Exception:
                    continue
    except Exception:
        pass
    return False


_ROW_FIELDS_JS = """
([sel, limit]) => {
  const rows = Array.from(document.querySelectorAll(sel));
  const textOf = (el) => el ? (el.innerText || '').trim() : '';
  return rows.slice(0, limit ?? rows.length).map((row) => {
    const find = (selectors) => {
      for (const s of selectors) {
        const el = row.querySelector(s);
        if (el && textOf(el)) return textOf(el);
      }
      return '';
    };
    return {
      title: find(['[class*="ConversationItemtitle"]:not([class*="Wrapper"])',
                   'div[class*="Itemtitle"]:not([class*="Wrapper"])']),
      hint: find(['[class*="ConversationItemHinttextBox"]',
                  '[class*="ConversationItemDesc"] pre',
                  '[class*="Desc"] pre']),
      unread: find(['[class*="unread"]', '[class*="Unread"]', '[class*="badge"]', '[class*="Badge"]']),
      text: (row.innerText || '').trim(),
      secUid: row.getAttribute('data-sec-uid') || '',
      userId: row.getAttribute('data-user-id') || row.getAttribute('data-userid') || '',
      href: row.querySelector('a[href*="/user/"]')?.getAttribute('href') || '',
      avatar: row.querySelector('img')?.getAttribute('src') || ''
    };
  });
}
"""


async def read_rows_bulk(page, limit: int = 40) -> List[Dict[str, Any]]:
    """一次 evaluate 读取所有会话行的原始字段（不解析、不点击）。"""
    rows = []
    for selector in selectors().get("conversation_row", []):
        rows = await page.evaluate(_ROW_FIELDS_JS, [selector, limit])
        if rows:
            break
    out: List[Dict[str, Any]] = []
    for row in (rows or [])[:limit]:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "")
        if "\n" in title:
            title = title.splitlines()[0].strip()
        hint = str(row.get("hint") or "")
        if "\n" in hint:
            hint = hint.splitlines()[-1].strip()
        if not title and not hint:
            parsed = _split_row_text(str(row.get("text") or ""))
            title = parsed["nickname"]
            hint = parsed["preview"]
            unread = _parse_unread(parsed["unread"]) if parsed["unread"] else 0
        else:
            unread = _parse_unread(str(row.get("unread") or "")) if row.get("unread") else 0
        keys = _peer_keys(row)
        href = str(row.get("href") or "").strip()
        if keys:
            peer_key = f"url:{href.split('?', 1)[0].rstrip('/')}" if keys[0].startswith("url:") else keys[0]
        else:
            peer_key = _avatar_identity(str(row.get("avatar") or "")) or title
        out.append(
            {
                "peer_key": peer_key,
                "peer_nickname": title[:60],
                "preview": hint[:120],
                "unread_count": min(int(unread or 0), 99),
            }
        )
    return out


async def read_conversations(page, limit: int = 30) -> List[Dict[str, Any]]:
    """读取会话列表（昵称/预览/未读）。

    注意：页面可能自动打开某个会话，导致列表被聊天面板顶掉。
    行数过少时先按 Esc 退出会话，再读一次。
    """

    async def _collect() -> List[Dict[str, Any]]:
        rows = await _all_visible(page, "conversation_row")
        collected: List[Dict[str, Any]] = []
        for index, row in enumerate(rows[:limit]):
            try:
                text = (await row.inner_text() or "").strip()
            except Exception:
                continue
            fields = await _read_row_fields(row, text)
            if not fields["nickname"]:
                continue
            peer_key = await _row_peer_key(row, fields["nickname"])
            collected.append(
                {
                    "peer_key": peer_key,
                    "peer_nickname": fields["nickname"],
                    "preview": fields["preview"],
                    # 抖音列表里没有独立未读角标时按 0 处理；有角标且 >99 按 99 计
                    "unread_count": min(int(fields["unread"] or 0), 99),
                    "row_index": index,
                }
            )
        return collected

    conversations = await _collect()
    if len(conversations) <= 1:
        try:
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.6)
        except Exception:
            pass
        retry = await _collect()
        if len(retry) > len(conversations):
            conversations = retry
    return conversations


async def read_conversations_paged(
    page, limit: int = 120, *, max_scrolls: int = 20, settle_ms: int = 700
) -> Dict[str, Any]:
    """分页读取会话列表：滚动加载 + 去重，返回 (items, complete)。

    安全约定：只有「滚动到底 + 连续两次不再增长」才算 ``complete=True``；
    任何异常/超时都返回 ``complete=False``，调用方据此**不得**清理本地历史。
    """

    async def _scroll_container():
        try:
            first = page.locator(selectors().get("conversation_row", ["div"])[0]).first
            handle = await first.evaluate_handle(
                "el => { let n = el; while (n && n.scrollHeight <= n.clientHeight + 4) "
                "{ n = n.parentElement; } return n || el; }"
            )
            return handle.as_element()
        except Exception:
            return None

    collected: Dict[str, Dict[str, Any]] = {}
    complete = False
    box = await _scroll_container()

    async def _collect_once() -> None:
        rows = await _all_visible(page, "conversation_row")
        for index, row in enumerate(rows):
            try:
                text = (await row.inner_text() or "").strip()
            except Exception:
                continue
            fields = await _read_row_fields(row, text)
            if not fields["nickname"]:
                continue
            peer_key = await _row_peer_key(row, fields["nickname"])
            if peer_key in collected:
                continue
            collected[peer_key] = {
                "peer_key": peer_key,
                "peer_nickname": fields["nickname"],
                "preview": fields["preview"],
                "unread_count": min(int(fields["unread"] or 0), 99),
                "row_index": index,
            }

    try:
        stagnant = 0
        for _ in range(max_scrolls):
            await _collect_once()
            if len(collected) >= limit:
                complete = False
                break

            before = len(collected)
            at_bottom = False
            if box is not None:
                try:
                    metrics = await box.evaluate(
                        "el => { el.scrollTop = el.scrollHeight; "
                        "const atBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 4; "
                        "return {atBottom}; }"
                    )
                    at_bottom = bool(isinstance(metrics, dict) and metrics.get("atBottom"))
                except Exception:
                    at_bottom = False
            await asyncio.sleep(settle_ms / 1000)
            await _collect_once()
            after = len(collected)

            if after <= before:
                # 容器可能选错：用滚轮在列表区域再试一次
                try:
                    rows_now = await _all_visible(page, "conversation_row")
                    if rows_now:
                        geo = await rows_now[0].bounding_box()
                        if geo:
                            await page.mouse.move(
                                geo["x"] + geo["width"] / 2, geo["y"] + geo["height"] / 2
                            )
                            await page.mouse.wheel(0, 1200)
                            await asyncio.sleep(settle_ms / 1000)
                            await _collect_once()
                            after = len(collected)
                except Exception:
                    pass

            if after <= before:
                stagnant += 1
                if stagnant >= 2:
                    # 没有滚动容器的到底证据时，不能把“没有增长”当成完整列表。
                    complete = at_bottom
                    break
            else:
                stagnant = 0
    except Exception as exc:
        logger.warning(f"[DM] 分页读取异常，按未完成处理: {exc}")
        complete = False

    items = list(collected.values())[:limit]
    if len(items) >= limit:
        complete = False
    return {"items": items, "complete": complete}


async def _scroll_conversation_list_top(page) -> None:
    """把会话列表滚回顶部（分页扫描后目标行可能已被虚拟化滚出 DOM）。"""
    try:
        first = page.locator(selectors().get("conversation_row", ["div"])[0]).first
        await first.evaluate(
            "el => { let n = el; while (n && n.scrollHeight <= n.clientHeight + 4) { n = n.parentElement; }"
            " if (n) { n.scrollTop = 0; } }"
        )
    except Exception:
        pass


async def active_peer_matches(page, peer_key: str) -> bool:
    """An active panel must identify the recipient, independently of the clicked row."""
    key = _selection_peer_key(peer_key)
    if not _stable_peer_key(key):
        return False
    try:
        candidates = await page.evaluate("""
        () => {
          const title = document.querySelector('[class*="RightPanelHeadertitle"]');
          if (!title || !title.getClientRects().length) return [];
          const identity = title.closest('a[href], [data-sec-uid], [data-user-id], [data-userid]');
          return [title, identity, ...title.querySelectorAll('a[href], [data-sec-uid], [data-user-id], [data-userid]')]
            .filter(Boolean).map(el => ({
              secUid: el.getAttribute('data-sec-uid'),
              userId: el.getAttribute('data-user-id') || el.getAttribute('data-userid'),
              href: el.getAttribute('href')
            }));
        }
        """)
    except Exception:
        return False
    if key.startswith("url:"):
        matches = {_profile_identity(row.get("href") or "") for row in candidates or []} - {""}
        return matches == {key}
    return any(
        {f"id:{row[field]}" for row in candidates or [] if row.get(field)} == {key}
        for field in ("secUid", "userId")
    )


async def open_conversation(page, peer_nickname: str = "", peer_key: str = "") -> bool:
    """Select by stable identity; the legacy nickname argument is ignored."""
    key = _selection_peer_key(peer_key)
    if not _stable_peer_key(key):
        return False
    for attempt in range(2):
        for selector in selectors().get("conversation_row", []):
            try:
                rows = await page.evaluate(_ROW_FIELDS_JS, [selector, None])
                matches = [index for index, row in enumerate(rows) if key in _peer_keys(row)]
                if len(matches) > 1:
                    return False
                if not matches:
                    continue
                # Pin the actual element. A locator by position can resolve to a
                # different row if a new message reorders the list before click.
                row = await page.locator(selector).nth(matches[0]).element_handle(timeout=3000)
                if row is None or not await _row_matches(row, key):
                    return False
                await row.click(timeout=3000)
            except Exception as exc:
                logger.debug(f"[DM] 点击会话失败 selector={selector}: {exc}")
                return False
            deadline = asyncio.get_running_loop().time() + 4
            while asyncio.get_running_loop().time() < deadline:
                if await active_peer_matches(page, key):
                    return True
                await asyncio.sleep(0.06)
            return False
        if attempt == 0:
            await _scroll_conversation_list_top(page)
            await asyncio.sleep(0.4)

    return False


async def _row_matches(row: Any, key: str) -> bool:
    if key.startswith("id:"):
        for attr in ("data-sec-uid", "data-user-id", "data-userid"):
            if (await row.get_attribute(attr) or "").strip() == key[3:]:
                return True
        return False
    hrefs = await row.eval_on_selector_all("a[href]", "els => els.map(el => el.getAttribute('href'))")
    return any(_profile_identity(href or "") == key for href in hrefs)

def direction_from_class(class_name: str) -> str:
    """从气泡 class 判断方向。

    实测结构：我方消息带 ``messageMessageBoxisFromMe``，对方消息没有。
    这个信号比几何位置可靠，优先使用；类名不可用时返回 ``unknown``。
    """
    text = str(class_name or "")
    if "isFromMe" in text:
        return "out"
    if "messageMessageBoxcontentBox" in text or "MessageBoxContent" in text:
        return "in"
    return "unknown"


async def _bubble_direction(bubble: Any) -> str:
    """读取气泡 class 得到方向；class 不在自身时向上找带 contentBox 的容器。"""
    class_name = ""
    try:
        class_name = await bubble.evaluate("el => el.className || ''")
    except Exception:
        class_name = ""
    direction = direction_from_class(class_name)
    if direction != "unknown":
        return direction
    try:
        parent_class = await bubble.evaluate(
            "el => { const box = el.closest('[class*=\"messageMessageBoxcontentBox\"]'); "
            "return box ? box.className : ''; }"
        )
    except Exception:
        parent_class = ""
    return direction_from_class(parent_class)


async def read_thread(page, limit: int = 60) -> List[Dict[str, Any]]:
    """读取当前会话的消息气泡。

    方向优先用气泡 class 判定（``isFromMe``）；
    类名不可用时**不**用整个 viewport 的中线猜测，直接记 ``unknown``，
    避免把方向判错进而影响“我方回显”和未读推断。
    """
    bubbles = await _all_visible(page, "message_bubble")
    if not bubbles:
        # 刚切换会话时气泡可能还没渲染，稍等再读一次
        for _ in range(3):
            await asyncio.sleep(0.8)
            bubbles = await _all_visible(page, "message_bubble")
            if bubbles:
                break
    if not bubbles:
        return []

    # Douyin can render a reverse-ordered DOM: the first node is at the
    # bottom of the chat and is the newest message. Apply the limit only
    # after normalizing to the visual top-to-bottom order.
    positioned = []
    for bubble in bubbles:
        try:
            top = await bubble.evaluate("el => el.getBoundingClientRect().top")
            positioned.append((top, bubble))
        except Exception:
            continue
    positioned.sort(key=lambda item: item[0])

    out: List[Dict[str, Any]] = []
    for _, bubble in positioned[-limit:]:
        try:
            text = (await bubble.inner_text() or "").strip()
        except Exception:
            continue
        if not text:
            continue
        metadata = {}
        try:
            metadata = await bubble.evaluate(
                "el => {"
                " const root = el.closest('[data-message-id],[data-msg-id]') || el.closest('[data-e2e=chat-message]') || el;"
                " const times = root.querySelectorAll('time[datetime]');"
                " const id = root.getAttribute('data-message-id');"
                " const msgId = root.getAttribute('data-msg-id');"
                " return {"
                "   id: id && msgId && id !== msgId ? '' : (id || msgId || ''),"
                "   sent_at: times.length === 1 ? times[0].getAttribute('datetime') : ''"
                " };"
                "}"
            ) or {}
        except Exception:
            metadata = {}
        out.append(
            {
                "content": text[:500],
                "direction": await _bubble_direction(bubble),
                "platform_message_id": str(metadata.get("id") or "").strip(),
                "sent_at": str(metadata.get("sent_at") or "").strip(),
            }
        )
    return out

async def _read_hint(page) -> str:
    for group in ("hint_text",):
        element = await _first_visible(page, group, timeout_ms=800)
        if element is not None:
            try:
                return (await element.inner_text() or "").strip()[:200]
            except Exception:
                continue
    return ""


def _normalize_text(value: str) -> str:
    """比对气泡文本时忽略空白/零宽字符。"""
    text = str(value or "")
    for char in ("\u200b", "\u200c", "\u200d", "\ufeff", "\xa0", " "):
        text = text.replace(char, "")
    return text.strip()


async def send_in_opened_conversation(page, text: str, *, peer_key: str) -> DmResult:
    """Submit once to a verified peer and look for a new outgoing bubble."""
    async def matches() -> bool:
        return await active_peer_matches(page, peer_key)

    return await _send_verified(page, page, text, matches)


async def _send_verified(
    page, panel, text: str, matches: Callable[[], Awaitable[bool]]
) -> DmResult:
    payload = (text or "").strip()
    if not payload:
        return DmResult.failed(DmReason.PAGE_ERROR, "内容为空")
    if not await matches():
        return DmResult.failed(DmReason.IDENTITY_MISMATCH, "无法确认当前会话收件人")

    box = await _first_visible(panel, "message_input", timeout_ms=6000)
    if box is None:
        hint = await _read_hint(page)
        return DmResult.from_hint(hint, detail="未找到输入框") or DmResult.failed(
            DmReason.PAGE_ERROR, "未找到消息输入框"
        )

    target = _normalize_text(payload)

    async def matching_bubbles() -> int:
        count = 0
        for bubble in await _all_visible(panel, "message_bubble"):
            try:
                if (
                    _normalize_text(await bubble.inner_text() or "") == target
                    and await _bubble_direction(bubble) == "out"
                ):
                    count += 1
            except Exception:
                continue
        return count

    before = await matching_bubbles()
    previous_hint = await _read_hint(page)
    try:
        await box.click()
        await box.fill("")
        await box.type(payload, delay=30)
    except Exception as exc:
        return DmResult.failed(DmReason.PAGE_ERROR, f"输入失败: {exc}")

    send_btn = await _first_visible(panel, "send_button", timeout_ms=1800)
    if not await matches():
        return DmResult.failed(DmReason.IDENTITY_MISMATCH, "发送前会话身份发生变化")
    try:
        if send_btn is not None:
            await send_btn.click()
        else:
            await box.press("Enter")
    except Exception as exc:
        # A dispatch error does not prove that the click never reached the page.
        logger.debug(f"[DM] 发送动作未确认: {exc}")
        return DmResult.uncertain(DmReason.NO_CONFIRMATION, "发送动作未确认，请先核对会话记录")

    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SEND_TIMEOUT_MS / 1000
    cleared_at = None
    while loop.time() < deadline:
        await asyncio.sleep(0.3)
        if not await matches():
            break
        hint = await _read_hint(page)
        if hint and hint != previous_hint:
            mapped = DmResult.from_hint(hint, detail=hint)
            if mapped is not None:
                return mapped
        if await matching_bubbles() > before and await matches():
            return DmResult.sent("bubble_confirmed", confirmation="outgoing_bubble")
        try:
            remaining = await box.inner_text()
        except Exception:
            remaining = None
        if remaining is not None and not _normalize_text(remaining):
            if cleared_at is None:
                cleared_at = loop.time()
            elif loop.time() - cleared_at >= 1.6:
                break

    return DmResult.uncertain(DmReason.NO_CONFIRMATION, "未确认发送结果，请先核对会话记录")



async def read_follow_gate(page) -> str:
    """判断当前会话能否发私信。

    返回 ``blocked`` / ``ok`` / ``unknown``：
    - 只在**读到明确负面提示**时返回 blocked（避免误判导致发不出去）；
    - 读不到任何信息时返回 unknown，调用方应继续尝试发送。
    """
    markers_blocked = ("互相关注", "请先关注", "无法发送", "对方设置了隐私", "不接收")
    try:
        text = ""
        # 会话正文可能包含“请先关注”等普通历史消息。只读取提示节点，
        # 让真正的发送结果负责确认可发状态，避免正文内容误拦截。
        for group in ("hint_text",):
            element = await _first_visible(page, group, timeout_ms=600)
            if element is not None:
                try:
                    text += "\n" + (await element.inner_text() or "")
                except Exception:
                    continue
        if not text.strip():
            return "unknown"
        if any(marker in text for marker in markers_blocked):
            return "blocked"
        return "ok"
    except Exception:
        return "unknown"


def _profile_avatar_asset(source: str) -> str:
    """Locate a candidate across Douyin's avatar sizes and CDN hosts."""
    try:
        url = urlsplit(source or "")
    except ValueError:
        return ""
    if url.scheme != "https" or not (url.hostname or "").endswith(".douyinpic.com"):
        return ""
    match = re.search(r"/aweme-avatar/([A-Za-z0-9_-]+)(?=[.~]|$)", url.path)
    return match[1] if match else ""


@dataclass(frozen=True)
class VerifiedChat:
    peer_key: str
    panel: Any
    matches: Callable[[], Awaitable[bool]]


async def verify_avatar_chat(
    page, *, candidate_key: str = "", avatar: str = "", expected_peer: str = ""
) -> Optional[VerifiedChat]:
    """Use an avatar only to locate a row. The pinned chat header must open a profile."""
    if not avatar and not candidate_key.startswith("avatar:"):
        return None

    def row_matches(source: str) -> bool:
        return (
            _profile_avatar_asset(source) == avatar if avatar
            else _avatar_identity(source or "") == candidate_key
        )

    try:
        row_selector = None
        for selector in selectors().get("conversation_row", []):
            rows = await page.evaluate(_ROW_FIELDS_JS, [selector, None])
            if rows:
                row_selector = selector
                break
        if row_selector is None:
            return None
        candidates = [
            index for index, row in enumerate(rows)
            if row_matches(row.get("avatar") or "")
        ]
        if len(candidates) != 1:
            return None
        source = rows[candidates[0]].get("avatar") or ""
        asset = _profile_avatar_asset(source)
        if not asset:
            return None
        row = await page.locator(row_selector).nth(candidates[0]).element_handle(timeout=3000)
        if row is None or not row_matches(await row.eval_on_selector(
            "img", "img => img.getAttribute('src')"
        )):
            return None
        await row.click(timeout=3000)

        panel = page.locator(".componentsRightPanelwrapper:visible")
        user = panel.locator(".RightPanelHeaderconvHeader .RightPanelHeaderuser:visible")
        await user.wait_for(timeout=4000)
        pinned = await user.element_handle(timeout=2000)
        if pinned is None:
            return None

        async def header_identity():
            return await pinned.evaluate("""user => {
                const panel = user.closest('.componentsRightPanelwrapper');
                const title = user.querySelector('.RightPanelHeadertitle');
                const image = user.querySelector('img');
                if (!user.isConnected || !user.getClientRects().length ||
                    !panel || !panel.getClientRects().length || !title || !image) return null;
                return [title.textContent, image.getAttribute('src')];
            }""")

        deadline = asyncio.get_running_loop().time() + 4
        while True:
            before = await header_identity()
            if before and _profile_avatar_asset(before[1]) == asset:
                break
            if asyncio.get_running_loop().time() >= deadline:
                return None
            await asyncio.sleep(0.15)
        # The avatar selects a candidate. The popup opened by this exact
        # header proves who owns the active chat.
        async with page.expect_popup(timeout=5000) as opened:
            await pinned.click(timeout=3000)
        profile = await opened.value
        try:
            await profile.wait_for_url(lambda url: bool(_profile_identity(url)), timeout=8500)
            key = _profile_identity(profile.url)
            if not key or (expected_peer and expected_peer != key):
                return None
        finally:
            await profile.close()
    except Exception as exc:
        logger.debug(f"[DM] 无法核验聊天面板的主页: {exc}")
        return None

    async def matches() -> bool:
        try:
            return await header_identity() == before
        except Exception:
            return False

    return VerifiedChat(key, panel, matches) if await matches() else None


async def _send_from_matching_chat(page, key: str, text: str, avatar: str) -> DmResult:
    chat = (
        await verify_avatar_chat(page, avatar=avatar, expected_peer=key)
        if avatar and await open_dm_page(page) else None
    )
    if chat is None:
        return DmResult.failed(DmReason.IDENTITY_MISMATCH, "无法从聊天面板确认主页对应的收件人")
    return await send_in_verified_chat(page, text, chat)


async def send_in_verified_chat(page, text: str, chat: VerifiedChat) -> DmResult:
    return await _send_verified(page, chat.panel, text, chat.matches)


async def send_dm_on_profile(page, profile_url: str, text: str) -> DmResult:
    """从用户主页发起私信。"""
    key = _profile_identity(profile_url)
    if not key:
        return DmResult.failed(DmReason.IDENTITY_MISMATCH, "主页地址缺少稳定的用户标识")
    try:
        await page.goto(profile_url, timeout=_OPEN_TIMEOUT_MS, wait_until="domcontentloaded")
    except Exception as exc:
        return DmResult.failed(DmReason.PAGE_ERROR, f"打开主页失败: {exc}")

    if _profile_identity(page.url) != key:
        return DmResult.failed(DmReason.IDENTITY_MISMATCH, "打开的主页与目标不一致")
    button = await _first_visible(page, "profile_dm_button", timeout_ms=6000)
    if button is None:
        hint = await _read_hint(page)
        return (
            DmResult.from_hint(hint, detail="主页无可用私信按钮")
            or DmResult.failed(DmReason.PAGE_ERROR, "主页未见可用的私信入口")
        )
    avatars = set()
    try:
        # The profile header contains both the DM control and the user's picture.
        # Restrict the image lookup to that header and reject multiple assets.
        sources = await page.wait_for_function("""() => {
            const follow = [...document.querySelectorAll('[data-e2e="user-info-follow-btn"]')]
                .find(node => node.getClientRects().length);
            const header = follow?.parentElement?.parentElement?.parentElement?.parentElement;
            const sources = [...(header?.querySelectorAll('img') || [])]
                .map(img => img.getAttribute('src') || '').filter(src => src.includes('/aweme-avatar/'));
            return sources.length ? sources : false;
        }""", timeout=3500)
        try:
            avatars = {_profile_avatar_asset(source) for source in await sources.json_value()} - {""}
        finally:
            await sources.dispose()
    except Exception as exc:
        logger.debug(f"[DM] 主页头像暂不可用: {exc}")
    try:
        await button.click()
        await asyncio.sleep(1.0)
    except Exception as exc:
        return DmResult.failed(DmReason.PAGE_ERROR, f"点击私信入口失败: {exc}")

    if await active_peer_matches(page, key):
        return await send_in_opened_conversation(page, text, peer_key=key)
    hint = DmResult.from_hint(await _read_hint(page))
    if hint is not None:
        return hint
    return await _send_from_matching_chat(page, key, text, avatars.pop() if len(avatars) == 1 else "")
