from __future__ import annotations

from typing import Any, Awaitable, Callable, Dict
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
import re
import time


def _delete_response_matches(response: Any, cid: str) -> bool:
    try:
        request = response.request
        if str(request.method or "").upper() != "POST":
            return False
        path = urlparse(str(response.url or "")).path.rstrip("/")
        if path != "/aweme/v1/web/comment/delete":
            return False
        query = parse_qs(urlparse(str(response.url or "")).query)
        return str((query.get("cid") or [""])[0]) == str(cid)
    except Exception:
        return False


async def _open_douyin_comment_panel(page: Any) -> bool:
    from fastapi_app.api.v1.account_warmup.router import _open_comment_panel

    return bool(await _open_comment_panel(page))


async def _dismiss_douyin_login_save_prompt(page: Any) -> bool:
    """Handle Douyin's optional save-login prompt, preferring ``保存``."""
    locator_factory = getattr(page, "locator", None)
    if callable(locator_factory):
        try:
            dialogs = locator_factory(
                '[role="dialog"], .semi-modal, .semi-dialog, body > div'
            ).filter(has_text=re.compile(r"保存登录信息"))
            for dialog_index in range(await dialogs.count() - 1, -1, -1):
                dialog = dialogs.nth(dialog_index)
                if not await dialog.is_visible():
                    continue

                save_buttons = dialog.get_by_role(
                    "button", name=re.compile(r"^保存$")
                )
                for button_index in range(await save_buttons.count() - 1, -1, -1):
                    button = save_buttons.nth(button_index)
                    if not await button.is_visible():
                        continue
                    await button.hover(timeout=1500)
                    await button.click(timeout=2500)
                    return True

                cancel_buttons = dialog.get_by_role(
                    "button", name=re.compile(r"^取消$")
                )
                for button_index in range(await cancel_buttons.count() - 1, -1, -1):
                    button = cancel_buttons.nth(button_index)
                    if not await button.is_visible():
                        continue
                    await button.hover(timeout=1500)
                    await button.click(timeout=2500)
                    return True
        except Exception:
            pass

    return bool(
        await page.evaluate(
            r"""
            () => {
                const visible = (element) => {
                    const style = window.getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        Number(style.opacity || 1) > 0 && rect.width > 4 && rect.height > 4;
                };
                const containers = Array.from(document.querySelectorAll(
                    '[role="dialog"], .semi-modal, .semi-dialog, body > div'
                )).filter(visible).filter((element) =>
                    (element.innerText || element.textContent || '').includes('保存登录信息')
                );
                containers.sort((a, b) => {
                    const ar = a.getBoundingClientRect();
                    const br = b.getBoundingClientRect();
                    return (ar.width * ar.height) - (br.width * br.height);
                });
                for (const container of containers) {
                    const buttons = Array.from(container.querySelectorAll(
                        'button, [role="button"]'
                    )).filter(visible);
                    const save = buttons.find((element) =>
                        (element.innerText || element.textContent || '').replace(/\s+/g, ' ').trim() === '保存'
                    );
                    if (save) {
                        save.click();
                        return true;
                    }
                    const cancel = buttons.find((element) =>
                        (element.innerText || element.textContent || '').replace(/\s+/g, ' ').trim() === '取消'
                    );
                    if (cancel) {
                        cancel.click();
                        return true;
                    }
                }
                return false;
            }
            """
        )
    )


async def _click_comment_more_by_cid(page: Any, cid: str) -> bool:
    locator_factory = getattr(page, "locator", None)
    if callable(locator_factory):
        try:
            target = locator_factory(f'[id="tooltip_{cid}"]').first
            if await target.count() > 0 and await target.is_visible():
                await target.scroll_into_view_if_needed(timeout=2000)
                await target.hover(timeout=2000)
                await target.click(timeout=2500)
                return True
        except Exception:
            pass

    return bool(
        await page.evaluate(
            r"""
            (targetCid) => {
                const visible = (element) => {
                    const style = window.getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        Number(style.opacity || 1) > 0 && rect.width > 4 && rect.height > 4;
                };
                const escapedCid = CSS.escape(String(targetCid));
                const selectors = [
                    `#tooltip_${escapedCid}`,
                    `[data-comment-id="${escapedCid}"]`,
                    `[data-cid="${escapedCid}"]`,
                    `[comment-id="${escapedCid}"]`,
                    `[data-commentid="${escapedCid}"]`,
                ];
                const target = selectors
                    .map((selector) => document.querySelector(selector))
                    .find((element) => element && visible(element));
                if (!target) return false;
                target.scrollIntoView({ block: 'center', inline: 'nearest' });

                if (
                    target.id === `tooltip_${targetCid}` ||
                    target.matches('[data-e2e="video-comment-more"]')
                ) {
                    target.click();
                    return true;
                }

                let node = target;
                for (let depth = 0; node && depth < 9; depth += 1, node = node.parentElement) {
                    const actions = Array.from(node.querySelectorAll(
                        '[data-e2e="video-comment-more"], [id^="tooltip_"], button, [role="button"], span, div'
                    ))
                        .filter(visible)
                        .filter((element) => {
                            const label = [
                                element.getAttribute('aria-label') || '',
                                element.getAttribute('title') || '',
                                element.textContent || ''
                            ].join(' ').replace(/\s+/g, ' ').trim();
                            return element.getAttribute('data-e2e') === 'video-comment-more' ||
                                element.id === `tooltip_${targetCid}` ||
                                label === '更多' || label === '更多操作' || label === '...' ||
                                label === '···' || label === '•••';
                        });
                    if (actions.length) {
                        actions[actions.length - 1].click();
                        return true;
                    }
                }
                return false;
            }
            """,
            str(cid),
        )
    )


async def _find_comment_more_by_cid_with_scroll(
    page: Any,
    cid: str,
    *,
    max_rounds: int = 8,
) -> bool:
    """Find an exact CID with a small bounded virtual-list hydration fallback."""
    if await _click_comment_more_by_cid(page, cid):
        return True

    stalled_rounds = 0
    for _ in range(max(1, int(max_rounds))):
        state = await page.evaluate(
            r"""
            () => {
                const visible = (element) => {
                    const style = window.getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        rect.width > 4 && rect.height > 4;
                };
                const input = Array.from(document.querySelectorAll(
                    'input[placeholder*="评论"], textarea[placeholder*="评论"], [contenteditable="true"]'
                )).find(visible);
                const candidates = [];
                if (input) {
                    let node = input.parentElement;
                    for (let depth = 0; node && depth < 24; depth += 1, node = node.parentElement) {
                        if (node.scrollHeight > node.clientHeight + 100) candidates.push(node);
                    }
                }
                const allScrollable = [];
                for (const node of document.querySelectorAll('div')) {
                    if (node.scrollHeight > node.clientHeight + 100 && visible(node)) {
                        allScrollable.push(node);
                    }
                }
                const unique = [...new Set(candidates)];
                const containing = input
                    ? allScrollable.filter((node) => node.contains(input))
                    : [];
                const pool = containing.length ? containing : [...new Set([...unique, ...allScrollable])];
                pool.sort((a, b) => {
                    const aDistance = a.contains(input) ? a.scrollHeight - a.clientHeight : Number.MAX_SAFE_INTEGER;
                    const bDistance = b.contains(input) ? b.scrollHeight - b.clientHeight : Number.MAX_SAFE_INTEGER;
                    if (aDistance !== bDistance) return aDistance - bDistance;
                    return (b.scrollHeight - b.clientHeight) - (a.scrollHeight - a.clientHeight);
                });
                const target = pool[0];
                if (!target) return {ok: false, top: 0, nextTop: 0, height: 0};
                const oldTop = target.scrollTop;
                const step = Math.max(420, Math.floor(target.clientHeight * 0.78));
                target.scrollTop = Math.min(target.scrollHeight, oldTop + step);
                return {
                    ok: true,
                    top: oldTop,
                    nextTop: target.scrollTop,
                    height: target.scrollHeight,
                };
            }
            """
        )
        if not isinstance(state, dict) or not state.get("ok"):
            break
        if await _click_comment_more_by_cid(page, cid):
            return True
        if float(state.get("nextTop", 0)) <= float(state.get("top", 0)) + 2:
            stalled_rounds += 1
        else:
            stalled_rounds = 0
        if stalled_rounds >= 2:
            break
        await page.wait_for_timeout(900)

    return await _click_comment_more_by_cid(page, cid)


async def _wait_for_comment_cid(
    page: Any,
    cid: str,
    *,
    timeout_ms: int = 30000,
) -> bool:
    """Wait for the virtual comment list to mount the exact CID action node."""
    locator_factory = getattr(page, "locator", None)
    if not callable(locator_factory):
        # Unit-test doubles and non-Playwright adapters cannot observe the
        # virtual list. Let the caller use its own bounded fallback instead.
        return False

    deadline = time.monotonic() + max(0, int(timeout_ms)) / 1000

    while True:
        try:
            target = locator_factory(f'[id="tooltip_{cid}"]').first
            if await target.count() > 0 and await target.is_visible():
                return True
            present = await page.evaluate(
                "(value) => Boolean(document.querySelector(`#tooltip_${CSS.escape(String(value))}`))",
                str(cid),
            )
            if present:
                return True
        except Exception:
            pass

        if time.monotonic() >= deadline:
            return False

        # Trigger lazy loading in the comment list while preserving the current
        # account page and avoiding any text-based comment matching.
        await page.evaluate(
            r"""
            () => {
                const visible = (element) => {
                    const style = window.getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        Number(style.opacity || 1) > 0 && rect.width > 4 && rect.height > 4;
                };
                const input = Array.from(document.querySelectorAll(
                    'input[placeholder*="评论"], textarea[placeholder*="评论"], [contenteditable="true"]'
                )).find(visible);
                const pools = Array.from(document.querySelectorAll('div')).filter((node) =>
                    visible(node) && node.scrollHeight > node.clientHeight + 100 &&
                    (!input || node.contains(input))
                );
                pools.sort((a, b) => (b.scrollHeight - b.clientHeight) - (a.scrollHeight - a.clientHeight));
                const target = pools[0];
                if (target) {
                    const step = Math.max(360, Math.floor(target.clientHeight * 0.65));
                    target.scrollTop = Math.min(target.scrollHeight, target.scrollTop + step);
                    target.dispatchEvent(new Event('scroll', {bubbles: true}));
                }
            }
            """
        )
        await page.wait_for_timeout(650)


async def _has_visible_delete_action(page: Any) -> bool:
    return bool(
        await page.evaluate(
            r"""
            () => {
                const visible = (element) => {
                    const style = window.getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        Number(style.opacity || 1) > 0 && rect.width > 4 && rect.height > 4;
                };
                const labels = new Set(['删除评论', '删除', 'Delete comment', 'Delete']);
                return Array.from(document.querySelectorAll(
                    '.semi-portal button, .semi-portal [role="button"], .semi-portal li, '
                    + '.semi-portal span, .semi-portal div, [role="menuitem"]'
                )).filter(visible).some((element) => labels.has(
                    (element.innerText || element.textContent || '').replace(/\s+/g, ' ').trim()
                ));
            }
            """
        )
    )


async def _click_visible_delete_action(page: Any) -> bool:
    locator_factory = getattr(page, "locator", None)
    if callable(locator_factory):
        try:
            candidates = locator_factory(".semi-portal").get_by_text(
                re.compile(r"^(删除评论|删除|Delete comment|Delete)$")
            )
            for index in range((await candidates.count()) - 1, -1, -1):
                target = candidates.nth(index)
                if not await target.is_visible():
                    continue
                await target.hover(timeout=1500)
                await target.click(timeout=2500)
                return True
        except Exception:
            pass

    return bool(
        await page.evaluate(
            r"""
            () => {
                const visible = (element) => {
                    const style = window.getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        Number(style.opacity || 1) > 0 && rect.width > 4 && rect.height > 4;
                };
                const labels = new Set(['删除评论', '删除', 'Delete comment', 'Delete']);
                const candidates = Array.from(document.querySelectorAll(
                    '.semi-portal button, .semi-portal [role="button"], .semi-portal li, '
                    + '.semi-portal span, .semi-portal div, [role="menuitem"]'
                )).filter(visible).filter((element) => {
                    const label = (element.innerText || element.textContent || '')
                        .replace(/\s+/g, ' ').trim();
                    return labels.has(label);
                });
                if (!candidates.length) return false;
                candidates.sort((a, b) => {
                    const aDepth = (() => { let depth = 0; for (let n = a; n; n = n.parentElement) depth += 1; return depth; })();
                    const bDepth = (() => { let depth = 0; for (let n = b; n; n = n.parentElement) depth += 1; return depth; })();
                    if (aDepth !== bDepth) return bDepth - aDepth;
                    const aButton = a.matches('button, [role="button"]') ? 0 : 1;
                    const bButton = b.matches('button, [role="button"]') ? 0 : 1;
                    if (aButton !== bButton) return aButton - bButton;
                    const ar = a.getBoundingClientRect();
                    const br = b.getBoundingClientRect();
                    return (ar.width * ar.height) - (br.width * br.height);
                });
                candidates[0].click();
                return true;
            }
            """
        )
    )


async def _click_visible_delete_confirmation(page: Any) -> bool:
    locator_factory = getattr(page, "locator", None)
    if callable(locator_factory):
        try:
            dialogs = locator_factory('[role="dialog"], .semi-modal, .semi-dialog').filter(
                has_text=re.compile(r"删除.*评论|确认.*删除")
            )
            for dialog_index in range(await dialogs.count()):
                dialog = dialogs.nth(dialog_index)
                if not await dialog.is_visible():
                    continue
                buttons = dialog.get_by_role(
                    "button",
                    name=re.compile(r"^(确认删除|确定|删除|Delete)$"),
                )
                for button_index in range((await buttons.count()) - 1, -1, -1):
                    button = buttons.nth(button_index)
                    if await button.is_visible():
                        await button.click(timeout=2500)
                        return True
        except Exception:
            pass

    return bool(
        await page.evaluate(
            r"""
            () => {
                const visible = (element) => {
                    const style = window.getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                        Number(style.opacity || 1) > 0 && rect.width > 4 && rect.height > 4;
                };
                const dialogs = Array.from(document.querySelectorAll(
                    '[role="dialog"], .semi-modal, .semi-dialog'
                )).filter(visible).filter((element) =>
                    /删除.*评论|确认.*删除/.test(
                        (element.innerText || element.textContent || '').replace(/\s+/g, ' ')
                    )
                );
                const labels = new Set(['确认删除', '确定', '删除', 'Delete']);
                for (const dialog of dialogs) {
                    const buttons = Array.from(dialog.querySelectorAll(
                        'button, [role="button"]'
                    )).filter(visible).filter((element) => labels.has(
                        (element.innerText || element.textContent || '').replace(/\s+/g, ' ').trim()
                    ));
                    if (buttons.length) {
                        buttons[buttons.length - 1].click();
                        return true;
                    }
                }
                return false;
            }
            """
        )
    )


async def _trigger_native_delete(
    page: Any,
    cid: str,
    action: Callable[[], Awaitable[None]],
) -> Any:
    expect_response = getattr(page, "expect_response", None)
    if not callable(expect_response):
        raise RuntimeError("当前浏览器环境不支持监听抖音删除请求")

    try:
        async with expect_response(
            lambda response: _delete_response_matches(response, cid),
            timeout=15000,
        ) as response_info:
            await action()
        return await response_info.value
    except Exception as exc:
        if "Timeout" in type(exc).__name__ or "Timeout" in str(exc):
            raise RuntimeError("点击网页原生删除后，未捕获到对应 CID 的删除请求") from exc
        raise


def _with_comment_anchor(url: str, cid: str) -> str:
    """Ask Douyin's work page to hydrate one exact persisted comment."""
    candidate = str(url or "").strip()
    if not candidate or not cid:
        return candidate
    parsed = urlparse(candidate)
    query = parse_qs(parsed.query, keep_blank_values=True)
    query["comment_id"] = [str(cid)]
    return urlunparse(parsed._replace(query=urlencode(query, doseq=True)))


def _build_douyin_comment_open_urls(record: Dict[str, Any]) -> list[str]:
    urls: list[str] = []
    cid = str(record.get("cid") or "").strip()

    def _append(value: Any) -> None:
        candidate = str(value or "").strip()
        if candidate and candidate not in urls:
            urls.append(candidate)

    # Prefer the canonical work URL. A historical search URL may return HTTP
    # 200 while leaving the browser on the search results page, where the
    # target comment panel is not available.
    video_url = str(record.get("video_url") or "").strip()
    _append(_with_comment_anchor(video_url, cid))
    _append(video_url)

    aweme_id = str(record.get("aweme_id") or "").strip()
    if not aweme_id:
        for value in (record.get("original_page_url"), record.get("video_url")):
            candidate = str(value or "").strip()
            match = re.search(r"/video/(\d+)", candidate) or re.search(r"(?:[?&]|^)modal_id=(\d+)", candidate)
            if match:
                aweme_id = match.group(1)
                break

    if aweme_id:
        canonical_url = f"https://www.douyin.com/video/{aweme_id}"
        _append(_with_comment_anchor(canonical_url, cid))
        _append(canonical_url)
        original_url = str(record.get("original_page_url") or "").strip()
        _append(_with_comment_anchor(original_url, cid))
        _append(original_url)
        _append(f"https://www.douyin.com/search/{aweme_id}?type=video")
    else:
        original_url = str(record.get("original_page_url") or "").strip()
        _append(_with_comment_anchor(original_url, cid))
        _append(original_url)

    return urls


async def delete_douyin_comment_from_page(page: Any, record: Dict[str, Any]) -> Dict[str, Any]:
    """Delete an outbound comment through Douyin's native web UI.

    Outbound comments are comments made by the current account on somebody
    else's work.  The creator-center comment-management API handles comments
    received on the current account's own works, so it must not be used here.

    The persisted CID is the authoritative identifier.  Playwright locates the
    exact comment's native action control, lets Douyin's own page code generate
    the delete request, and accepts success only from that CID's response.
    """
    cid = str(record.get("cid") or "").strip()
    if not cid:
        raise ValueError("outbound comment record is missing cid")
    if not cid.isdigit():
        raise ValueError("outbound comment record contains an invalid cid")

    open_urls = _build_douyin_comment_open_urls(record)
    if not open_urls:
        raise ValueError("outbound comment record is missing video_url")

    last_error: Exception | None = None
    opened_url = ""

    for candidate_url in open_urls:
        try:
            await page.goto(candidate_url, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(1500)
            current_url = str(getattr(page, "url", "") or "")
            # Search pages can load successfully without opening the target
            # work. Keep trying canonical fallbacks instead of stopping here.
            if aweme_id := str(record.get("aweme_id") or "").strip():
                is_video_page = f"/video/{aweme_id}" in current_url
                is_target_modal = f"modal_id={aweme_id}" in current_url
                is_search_candidate = "/search/" in candidate_url
                if current_url and is_search_candidate and not (is_video_page or is_target_modal):
                    last_error = RuntimeError("抖音搜索页已打开，但目标作品未进入视频页")
                    continue
            opened_url = candidate_url
            break
        except Exception as exc:
            last_error = exc
            continue

    if not opened_url:
        error_text = str(last_error or "")
        if "ERR_NAME_NOT_RESOLVED" in error_text or "域名解析失败" in error_text:
            raise RuntimeError(
                "作品页打开失败：抖音域名无法解析。账号绑定代理已启用，但代理到抖音的网络通道不可用"
            ) from last_error
        raise RuntimeError(
            f"作品页打开失败，已尝试 {len(open_urls)} 个地址：{last_error}"
        ) from last_error

    try:
        dismissed = await _dismiss_douyin_login_save_prompt(page)
        if dismissed:
            await page.wait_for_timeout(500)
    except Exception:
        pass

    if not await _open_douyin_comment_panel(page):
        raise RuntimeError("作品页已打开，但评论面板无法打开")
    await page.wait_for_timeout(900)

    target_found = False
    menu_ready = False
    for attempt in range(3):
        try:
            dismissed = await _dismiss_douyin_login_save_prompt(page)
        except Exception:
            dismissed = False
        if dismissed:
            await page.wait_for_timeout(450)
            if not await _open_douyin_comment_panel(page):
                raise RuntimeError("处理登录信息弹窗后，评论面板无法重新打开")
            await page.wait_for_timeout(500)

        if attempt == 0:
            target_found = await _wait_for_comment_cid(page, cid, timeout_ms=30000)
            if not target_found:
                continue
            target_found = await _find_comment_more_by_cid_with_scroll(page, cid)
        else:
            target_found = await _click_comment_more_by_cid(page, cid)
        if not target_found:
            continue

        await page.wait_for_timeout(500)
        try:
            late_prompt = await _dismiss_douyin_login_save_prompt(page)
        except Exception:
            late_prompt = False
        if late_prompt:
            await page.wait_for_timeout(450)
            continue
        if await _has_visible_delete_action(page):
            menu_ready = True
            break

    if not target_found:
        raise RuntimeError(f"评论面板中未找到目标 CID：{cid}")
    if not menu_ready:
        raise RuntimeError("已找到目标评论，但网页原生删除菜单未能稳定展开")

    async def _perform_native_delete_action() -> None:
        if not await _click_visible_delete_action(page):
            raise RuntimeError("已找到目标评论，但未找到网页原生“删除评论”按钮")
        await page.wait_for_timeout(400)
        await _click_visible_delete_confirmation(page)

    delete_response = await _trigger_native_delete(
        page,
        cid,
        _perform_native_delete_action,
    )
    try:
        body = await delete_response.json()
    except Exception as exc:
        raise RuntimeError("抖音删除评论接口未返回有效 JSON") from exc
    body = body if isinstance(body, dict) else {}
    http_status = int(getattr(delete_response, "status", 0) or 0)
    status_code = body.get("status_code")
    success = http_status in range(200, 300) and str(status_code) == "0"
    if not success:
        message = str(
            body.get("status_msg")
            or body.get("message")
            or body.get("msg")
            or f"抖音网页原生删除请求失败：HTTP {http_status or '无响应'}"
        )
        raise RuntimeError(message)
    return {
        "cid": cid,
        "status": "deleted",
        "status_code": status_code,
        "http_status": http_status,
        "opened_url": opened_url,
        "response_url": str(getattr(delete_response, "url", "") or ""),
        "delete_path": "native_page_ui",
    }
