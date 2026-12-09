"""共享浏览器进程池：多个账号共用一份 Chromium，按 context 隔离。

背景
----
`playwright_context_factory` 原来每次调用都 `browser_launcher.launch()`，
于是每个账号一个完整浏览器进程（主进程 + GPU + 网络 ≈ 230MB 固定开销）。
实测两个账号：独立 822MB vs 共用 480MB，节省 42%；而 canvas / WebGL /
时区 / 屏幕等指纹信号完全相同（同一台机器、同一块显卡本来就一样）。

启用方式
--------
设置环境变量 ``SYNAPSE_SHARED_BROWSER=1``。默认关闭，行为与原来完全一致。

隔离保证
--------
- 每个账号仍是独立 ``BrowserContext``：cookie / localStorage / 代理 / UA 各自独立；
- 共享只在“浏览器进程”这一层，不跨账号共享页面或存储；
- 带持久化 profile（``use_persistent_profile``）的调用不参与共享，
  因为 ``launch_persistent_context`` 本身就是一账号一进程。

代理
----
浏览器级 ``proxy`` 无法在账号间共享不同出口，因此启用共享时，
工厂会把代理下沉到 **context 级**（`new_context(proxy=...)`），
保证每个账号仍然走自己的出口 IP。
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from hashlib import sha256
import json
import os
from typing import Any, Dict, Optional

from loguru import logger

ENV_ENABLED = "SYNAPSE_SHARED_BROWSER"
ENV_IDLE_SECONDS = "SYNAPSE_SHARED_BROWSER_IDLE_SECONDS"
DEFAULT_IDLE_SECONDS = 120

def shared_browser_enabled() -> bool:
    return os.getenv(ENV_ENABLED, "0").strip().lower() in {"1", "true", "yes", "on"}


def _idle_seconds() -> int:
    try:
        return max(5, int(os.getenv(ENV_IDLE_SECONDS, DEFAULT_IDLE_SECONDS)))
    except Exception:
        return DEFAULT_IDLE_SECONDS


def pool_key(launch_opts: Dict[str, Any], extra: str = "") -> str:
    """决定哪些启动参数相同的调用可以共用一个浏览器进程。"""
    material = json.dumps([launch_opts, extra], sort_keys=True, default=str)
    return sha256(material.encode()).hexdigest()


class SharedBrowserLease:
    """浏览器租约：调用方 `await browser.close()` 只会归还租约，不会真的关浏览器。"""

    is_shared_browser = True

    def __init__(self, browser: Any, on_release, context_proxy: Optional[Dict[str, Any]]):
        self._browser = browser
        self._on_release = on_release
        self._context_proxy = context_proxy
        self._released = False
        self._listeners: list[tuple[str, Any]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._browser, name)

    async def new_context(self, **kwargs):
        if self._context_proxy is not None:
            kwargs.setdefault("proxy", self._context_proxy)
        return await self._browser.new_context(**kwargs)

    def on(self, event: str, listener: Any) -> None:
        self._browser.on(event, listener)
        self._listeners.append((event, listener))

    def is_connected(self) -> bool:
        try:
            return bool(self._browser.is_connected())
        except Exception:
            return False

    async def close(self) -> None:
        if self._released:
            return
        self._released = True
        for event, listener in self._listeners:
            with suppress(Exception):
                self._browser.remove_listener(event, listener)
        self._listeners.clear()
        await self._on_release()


class _Entry:
    def __init__(self, browser: Any, driver: Any):
        self.browser = browser
        self.driver = driver
        self.refs = 0
        self.idle_handle: Optional[asyncio.TimerHandle] = None


class _LoopPool:
    def __init__(self):
        self._entries: Dict[str, _Entry] = {}
        self._lock = asyncio.Lock()
        self._retiring: set[asyncio.Task] = set()
        self._closing = False

    async def acquire(self, driver_factory, launch_opts, context_proxy=None) -> SharedBrowserLease:
        key = pool_key(launch_opts)
        async with self._lock:
            if self._closing:
                raise RuntimeError("Shared browser pool is shutting down")
            entry = self._entries.get(key)
            if entry is not None and not self._connected(entry.browser):
                logger.warning("[BrowserPool] Shared browser disconnected, relaunching")
                self._cancel_idle(entry)
                self._entries.pop(key, None)
                self._retire(entry)
                entry = None

            if entry is None:
                driver = await driver_factory().start()
                try:
                    browser = await driver.chromium.launch(**launch_opts)
                except BaseException:
                    with suppress(Exception):
                        await driver.stop()
                    raise
                entry = _Entry(browser, driver)
                self._entries[key] = entry
                logger.info(f"[BrowserPool] Launched shared browser key={key}")

            entry.refs += 1
            self._cancel_idle(entry)
            logger.debug(f"[BrowserPool] Acquired key={key} refs={entry.refs}")

        async def release() -> None:
            await self._release(key, entry)

        return SharedBrowserLease(entry.browser, release, context_proxy)

    async def _release(self, key: str, entry: _Entry) -> None:
        async with self._lock:
            if self._entries.get(key) is not entry:
                return
            entry.refs = max(0, entry.refs - 1)
            logger.debug(f"[BrowserPool] Released key={key} refs={entry.refs}")
            if entry.refs > 0:
                return
            # 没有账号在用了：延迟一段时间再关，方便紧接着的任务复用
            loop = asyncio.get_running_loop()
            entry.idle_handle = loop.call_later(_idle_seconds(), self._schedule_close, key, entry)

    def _schedule_close(self, key: str, entry: _Entry) -> None:
        if entry.refs > 0:
            return
        if self._entries.get(key) is entry:
            self._entries.pop(key, None)
            self._retire(entry)

    def _retire(self, entry: _Entry) -> None:
        task = asyncio.create_task(self._close_entry(entry))
        self._retiring.add(task)
        task.add_done_callback(self._retiring.discard)

    async def _close_entry(self, entry: _Entry) -> None:
        try:
            await entry.browser.close()
            logger.info("[BrowserPool] Closed idle shared browser")
        except Exception as exc:
            logger.warning(f"[BrowserPool] Failed to close shared browser: {exc}")
        finally:
            with suppress(Exception):
                await entry.driver.stop()

    @staticmethod
    def _connected(browser: Any) -> bool:
        try:
            return bool(browser.is_connected())
        except Exception:
            return False

    @staticmethod
    def _cancel_idle(entry: _Entry) -> None:
        if entry.idle_handle is not None:
            entry.idle_handle.cancel()
            entry.idle_handle = None

    async def close_all(self) -> None:
        async with self._lock:
            self._closing = True
            entries = list(self._entries.values())
            self._entries.clear()
            for entry in entries:
                self._cancel_idle(entry)
                self._retire(entry)
            closing = tuple(self._retiring)
        await asyncio.gather(*closing)

    def stats(self) -> Dict[str, Any]:
        return {
            "browsers": len(self._entries),
            "refs": {key: entry.refs for key, entry in self._entries.items()},
        }


class BrowserPool:
    """Keep pooled Playwright drivers on their owning service event loops."""

    def __init__(self):
        self._loops: dict[asyncio.AbstractEventLoop, _LoopPool] = {}

    def setup_loop(self) -> None:
        self._loops.setdefault(asyncio.get_running_loop(), _LoopPool())

    def manages_current_loop(self) -> bool:
        loop = asyncio.get_running_loop()
        if loop not in self._loops and shared_browser_enabled():
            self._loops[loop] = _LoopPool()
        return loop in self._loops

    async def acquire(
        self, launch_opts: Dict[str, Any], *, context_proxy: Optional[Dict[str, Any]] = None,
    ) -> SharedBrowserLease:
        from utils.playwright_provider import async_playwright

        loop = asyncio.get_running_loop()
        pool = self._loops.setdefault(loop, _LoopPool())
        return await pool.acquire(async_playwright, launch_opts, context_proxy)

    async def close_all(self) -> None:
        loop = asyncio.get_running_loop()
        if pool := self._loops.get(loop):
            try:
                await pool.close_all()
            finally:
                self._loops.pop(loop, None)

    def stats(self) -> Dict[str, Any]:
        pool = self._loops.get(asyncio.get_running_loop())
        return pool.stats() if pool else {"browsers": 0, "refs": {}}


browser_pool = BrowserPool()
