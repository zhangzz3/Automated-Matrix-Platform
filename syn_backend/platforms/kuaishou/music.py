"""Kuaishou creator page music selection for image posts.

Kuaishou exposes its music drawer only after the image editor is ready.  The
publisher therefore stores the user's account-scoped target and resolves it in
the real logged-in editor immediately before publishing.
"""
from __future__ import annotations

from typing import Any, Dict


def normalize_music_target(music: Dict[str, Any]) -> Dict[str, str]:
    name = " ".join(str(music.get("music_name") or "").split())
    author = " ".join(str(music.get("music_author") or "").split())
    if not name:
        raise ValueError("快手背景音乐缺少音乐名称")
    return {"music_name": name, "music_author": author, "source": "kuaishou"}


async def _first_visible(page, selectors):
    for selector in selectors:
        locator = page.locator(selector)
        for index in range(await locator.count()):
            candidate = locator.nth(index)
            try:
                if await candidate.is_visible():
                    return candidate
            except Exception:
                continue
    return None


async def select_music_from_editor(
    page, music: Dict[str, Any]
) -> Dict[str, Any]:
    """Search and mount one exact music name in the current Kuaishou editor."""
    target = normalize_music_target(music)
    trigger = await _first_visible(page, [
        "button:has-text('配乐')",
        "button:has-text('音乐')",
        "[role='button']:has-text('配乐')",
        "[role='button']:has-text('音乐')",
        "[aria-label*='配乐']",
        "[aria-label*='音乐']",
    ])
    if trigger is None:
        raise RuntimeError("快手图文编辑页未找到配乐入口，已停止发布")
    await trigger.click(timeout=5000)

    search = await _first_visible(page, [
        "input[placeholder*='搜索音乐']",
        "input[placeholder*='搜索歌曲']",
        "input[placeholder*='音乐']",
        "input[aria-label*='音乐']",
    ])
    if search is None:
        raise RuntimeError("快手配乐窗口未找到音乐搜索框，已停止发布")
    await search.fill(target["music_name"])
    await search.press("Enter")

    row = page.get_by_text(target["music_name"], exact=True)
    visible_rows = []
    for index in range(await row.count()):
        candidate = row.nth(index)
        try:
            if await candidate.is_visible():
                visible_rows.append(candidate)
        except Exception:
            continue
    if len(visible_rows) != 1:
        raise RuntimeError(
            f"快手音乐“{target['music_name']}”匹配到 "
            f"{len(visible_rows)} 个结果，已停止发布"
        )

    container = visible_rows[0].locator("xpath=..").locator("xpath=..")
    if target["music_author"]:
        author = container.get_by_text(target["music_author"], exact=True)
        if await author.count() == 0:
            raise RuntimeError("快手音乐作者与配置不符，已停止发布")
    use_button = await _first_visible(container, [
        "button:has-text('使用')",
        "button:has-text('选择')",
        "[role='button']:has-text('使用')",
        "[role='button']:has-text('选择')",
    ])
    if use_button is None:
        raise RuntimeError("快手音乐结果未找到“使用”按钮，已停止发布")
    await use_button.click(timeout=5000)

    # A successful click must leave the selected name visible in the editor.
    selected = page.get_by_text(target["music_name"], exact=True)
    if await selected.count() == 0:
        raise RuntimeError("快手发布页未确认已挂载所选音乐，已停止发布")
    return {**target, "verified": True, "verification": "editor_name_match"}
