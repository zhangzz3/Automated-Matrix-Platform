from __future__ import annotations

import glob
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from loguru import logger

from myUtils.browser_context import build_context_options, persistent_browser_manager
from myUtils.browser_pool import browser_pool, shared_browser_enabled
from myUtils.fingerprint_policy import get_fingerprint_policy, resolve_proxy
from utils.base_social_media import set_init_script

# 强制 WebRTC 不与直连网络通信，避免绕过代理泄漏真实公网 IP。
_WEBRTC_IP_GUARD_ARGS = (
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--force-webrtc-ip-handling-policy",
)


def _proxy_free_env(environment: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Build a per-browser environment without mutating the worker process."""
    source = environment if isinstance(environment, dict) else os.environ
    proxy_names = {"http_proxy", "https_proxy", "all_proxy"}
    return {
        str(name): str(value)
        for name, value in source.items()
        if str(name).lower() not in proxy_names
    }


PLATFORM_BROWSER_DEFAULTS: Dict[str, str] = {
    "douyin": "chromium",
    "kuaishou": "chromium",
    "xiaohongshu": "chromium",
    "channels": "chromium",
    "bilibili": "chromium",
    "tiktok": "chromium",
}


def _normalize_platform_key(platform: str | None) -> str:
    normalized = str(platform or "").strip().lower()
    if normalized == "tencent":
        return "channels"
    return normalized


def _normalize_browser_choice(choice: Any, fallback: str = "chromium") -> str:
    normalized = str(choice or "").strip().lower()
    if normalized in {"auto", "chromium", "firefox"}:
        return normalized
    return fallback


def _read_platform_browser_choice_from_env(platform: str) -> Any:
    env_name = f"SYNAPSE_PLATFORM_BROWSER_{platform.upper()}"
    value = os.getenv(env_name)
    if value is None and platform == "channels":
        value = os.getenv("SYNAPSE_PLATFORM_BROWSER_TENCENT")
    return value


def _load_platform_browser_preferences() -> Dict[str, str]:
    raw_preferences: Dict[str, Any] = {}

    env_payload = os.getenv("SYNAPSE_PLATFORM_BROWSER_PREFERENCES")
    if env_payload:
        try:
            raw_preferences.update(json.loads(env_payload))
        except Exception as exc:
            logger.warning(f"[playwright] Failed to parse SYNAPSE_PLATFORM_BROWSER_PREFERENCES: {exc}")

    settings_path = os.getenv("SYNAPSE_RUNTIME_SETTINGS_PATH")
    if settings_path:
        try:
            payload = json.loads(Path(settings_path).read_text(encoding="utf-8"))
            file_preferences = payload.get("platformBrowserPreferences")
            if isinstance(file_preferences, dict):
                raw_preferences.update(file_preferences)
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.warning(f"[playwright] Failed to load runtime settings from {settings_path}: {exc}")

    normalized: Dict[str, str] = {}
    for platform, default_choice in PLATFORM_BROWSER_DEFAULTS.items():
        env_override = _read_platform_browser_choice_from_env(platform)
        if env_override is not None:
            raw_preferences[platform] = env_override
        raw_value = raw_preferences.get(platform)
        if raw_value is None and platform == "channels":
            raw_value = raw_preferences.get("tencent")
        normalized[platform] = _normalize_browser_choice(raw_value, default_choice)
    return normalized


def _resolve_platform_browser_choice(platform: str | None) -> str:
    normalized_platform = _normalize_platform_key(platform)
    preferences = _load_platform_browser_preferences()
    default_choice = PLATFORM_BROWSER_DEFAULTS.get(normalized_platform, "chromium")
    preferred = _normalize_browser_choice(preferences.get(normalized_platform), default_choice)
    if preferred == "auto":
        return default_choice
    return preferred


def _resolve_local_firefox_path() -> str | None:
    def _normalize(candidate: str | Path | None) -> Path | None:
        if not candidate:
            return None
        path = Path(candidate)
        if not path.is_absolute():
            try:
                from config.conf import APP_ROOT

                path = Path(APP_ROOT) / path
            except Exception:
                path = Path(__file__).resolve().parents[2] / path
        return path.resolve()

    roots: list[Path] = []
    try:
        from config.conf import APP_ROOT

        roots.append(Path(APP_ROOT) / "browsers")
    except Exception:
        pass
    roots.append(Path(__file__).resolve().parents[2] / "browsers")

    for env_name in ("LOCAL_FIREFOX_PATH",):
        candidate = _normalize(os.getenv(env_name))
        if candidate and candidate.is_file():
            return str(candidate)

    for root in roots:
        root = root.resolve()
        if not root.exists():
            continue
        for pattern in ("firefox/firefox-*/firefox/firefox.exe", "firefox-*/firefox/firefox.exe"):
            matches = sorted(glob.glob(str(root / pattern)))
            if matches:
                return str(Path(matches[-1]).resolve())

    return None


def _sanitize_launch_options(browser_choice: str, launch_opts: Dict[str, Any]) -> Dict[str, Any]:
    normalized_choice = _normalize_browser_choice(browser_choice)
    sanitized = dict(launch_opts)
    args = list(sanitized.get("args", []))
    if normalized_choice == "firefox":
        chromium_only_args = {
            "--disable-blink-features=AutomationControlled",
            "--disable-setuid-sandbox",
            "--disable-features=Geolocation",
            "--disable-geolocation",
            "--no-sandbox",
            "--no-proxy-server",
            "--proxy-bypass-list=*",
        }
        args = [arg for arg in args if arg not in chromium_only_args]
    else:
        # WebRTC 的 UDP/STUN 会绕过 HTTP/SOCKS 代理直连外网，把真实公网 IP
        # 暴露给页面（代理形同虚设）。这两个开关强制 WebRTC 只走已代理的路径。
        for guard in _WEBRTC_IP_GUARD_ARGS:
            flag = guard.split("=", 1)[0]
            if not any(str(arg).startswith(flag) for arg in args):
                args.append(guard)
    sanitized["args"] = args
    return sanitized


def _resolve_local_chrome_path(headless: bool) -> str | None:
    def _normalize(candidate: str | Path | None) -> Path | None:
        if not candidate:
            return None
        path = Path(candidate)
        if not path.is_absolute():
            try:
                from config.conf import APP_ROOT

                path = Path(APP_ROOT) / path
            except Exception:
                path = Path(__file__).resolve().parents[2] / path
        return path.resolve()

    def _is_legacy_bundled_chrome(candidate: Path) -> bool:
        normalized = str(candidate).replace("/", "\\").lower()
        return (
            "\\browsers\\chromium\\chromium-" in normalized
            or "\\browsers\\chrome-for-testing\\" in normalized
        )

    roots: list[Path] = []
    try:
        from config.conf import APP_ROOT

        roots.append(Path(APP_ROOT) / "browsers")
    except Exception:
        pass
    roots.append(Path(__file__).resolve().parents[2] / "browsers")

    def _find_matching(patterns: tuple[str, ...]) -> Path | None:
        seen: set[str] = set()
        for root in roots:
            root = root.resolve()
            key = str(root).lower()
            if key in seen or not root.exists():
                continue
            seen.add(key)
            for pattern in patterns:
                matches = sorted(glob.glob(str(root / pattern)))
                if matches:
                    return Path(matches[-1])
        return None

    preferred_chrome_path = _find_matching(("chromium/hibbiki-*/Chrome-bin/chrome.exe",))

    env_names = ["LOCAL_CHROME_PATH"]
    if headless:
        env_names.append("LOCAL_CHROME_HEADLESS_SHELL_PATH")

    for env_name in env_names:
        candidate = _normalize(os.getenv(env_name))
        if candidate and candidate.is_file():
            if env_name == "LOCAL_CHROME_PATH" and preferred_chrome_path and _is_legacy_bundled_chrome(candidate):
                return str(preferred_chrome_path)
            return str(candidate)

    try:
        from config.conf import LOCAL_CHROME_HEADLESS_SHELL_PATH, LOCAL_CHROME_PATH

        configured_paths = [LOCAL_CHROME_PATH]
        if headless:
            configured_paths.append(LOCAL_CHROME_HEADLESS_SHELL_PATH)

        for configured in configured_paths:
            candidate = _normalize(configured)
            if candidate and candidate.is_file():
                if preferred_chrome_path and _is_legacy_bundled_chrome(candidate):
                    return str(preferred_chrome_path)
                return str(candidate)
    except Exception:
        pass

    patterns = [
        "chromium/hibbiki-*/Chrome-bin/chrome.exe",
        "chromium/chromium-*/chrome-win64/chrome.exe",
        "chromium/chromium-*/chrome-win/chrome.exe",
        "chrome-for-testing/chrome-*/chrome-win64/chrome.exe",
    ]
    if headless:
        patterns.append("chromium_headless_shell-*/chrome-headless-shell-win64/chrome-headless-shell.exe")
    match = _find_matching(patterns)
    return str(match) if match else None


async def create_context_with_policy(
    playwright,
    *,
    platform: str,
    account_id: Optional[str],
    headless: bool,
    storage_state: Any = None,
    force_ephemeral: bool = False,
    allow_shared_browser: bool = False,
    disable_proxy: bool = False,
    ignore_policy_proxy: bool = False,
    enable_fingerprint_init_script: bool = True,
    enable_stealth_init_script: bool = True,
    require_fingerprint: bool = False,
    base_context_opts: Optional[Dict[str, Any]] = None,
    context_option_overrides: Optional[Dict[str, Any]] = None,
    launch_kwargs: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Any], Any, Optional[Dict[str, Any]], Dict[str, Any]]:
    """
    Build a Playwright context with fingerprint policy, proxy, and persistence.
    Returns (browser, context, fingerprint, policy).
    """
    policy = get_fingerprint_policy(account_id, platform)
    apply_fingerprint = bool(policy.get("apply_fingerprint", True)) and bool(account_id)
    apply_stealth = bool(policy.get("apply_stealth", True))
    use_persistent_profile = bool(policy.get("use_persistent_profile", True)) and bool(account_id)
    user_id = None
    if account_id:
        try:
            from myUtils.cookie_manager import cookie_manager

            acc = cookie_manager.get_account_by_id(account_id)
            user_id = acc.get("user_id") if acc else None
        except Exception as e:
            logger.warning(f"[playwright] Failed to load user_id: {e}")
    if use_persistent_profile and not user_id:
        logger.warning("[playwright] Missing user_id; disabling persistent profile")
        use_persistent_profile = False
    if apply_fingerprint and not user_id:
        logger.warning("[playwright] Missing user_id; disabling fingerprint injection")
        apply_fingerprint = False
    if apply_stealth and not user_id:
        logger.warning("[playwright] Missing user_id; disabling stealth init")
        apply_stealth = False
    if require_fingerprint and not apply_fingerprint:
        raise RuntimeError("账号稳定指纹不可用，已停止创建浏览器上下文")
    if force_ephemeral:
        use_persistent_profile = False
    if storage_state is not None and use_persistent_profile:
        use_persistent_profile = False

    browser_choice = _resolve_platform_browser_choice(platform)
    browser_launcher = getattr(playwright, browser_choice, playwright.chromium)
    launch_opts = {"headless": headless}
    if launch_kwargs:
        launch_opts.update(launch_kwargs)
    launch_opts = _sanitize_launch_options(browser_choice, launch_opts)

    if "executable_path" not in launch_opts:
        if browser_choice == "firefox":
            firefox_path = _resolve_local_firefox_path()
            if firefox_path:
                launch_opts["executable_path"] = firefox_path
                logger.info(f"[playwright] Using local firefox executable for {platform}: {firefox_path}")
            else:
                logger.debug(f"[playwright] No local firefox executable detected for {platform}, using runtime default")
        else:
            chrome_path = _resolve_local_chrome_path(headless)
            if chrome_path:
                launch_opts["executable_path"] = chrome_path
                logger.info(f"[playwright] Using local chrome executable for {platform}: {chrome_path}")
            else:
                logger.debug(f"[playwright] No local chrome executable detected for {platform}, using runtime default")

    if disable_proxy:
        launch_opts["env"] = _proxy_free_env(launch_opts.get("env"))
        if browser_choice == "chromium":
            launch_opts.setdefault("args", [])
            launch_opts["args"].extend([
                "--no-proxy-server",
                "--proxy-bypass-list=*",
            ])
    elif not ignore_policy_proxy:
        proxy = resolve_proxy(policy)
        if proxy:
            launch_opts["proxy"] = proxy

    # 共享浏览器模式下，浏览器级代理无法让不同账号走不同出口，
    # 因此把代理下沉到 context 级（每个账号仍然各自独立出口 IP）。
    share_browser = (
        allow_shared_browser
        and shared_browser_enabled()
        and browser_pool.manages_current_loop()
        and not use_persistent_profile
        and browser_choice == "chromium"
    )
    context_proxy: Optional[Dict[str, Any]] = None
    if share_browser and isinstance(launch_opts.get("proxy"), dict):
        context_proxy = launch_opts.pop("proxy")

    context_opts = build_context_options(**(base_context_opts or {}))
    if storage_state is not None:
        context_opts["storage_state"] = storage_state

    fingerprint = None
    if apply_fingerprint:
        try:
            from myUtils.device_fingerprint import device_fingerprint_manager

            fingerprint = device_fingerprint_manager.get_or_create_fingerprint(
                account_id=account_id,
                user_id=user_id,
                platform=platform,
                policy=policy,
            )
            context_opts = device_fingerprint_manager.apply_to_context(fingerprint, context_opts)
        except Exception as e:
            logger.warning(f"[fp] apply failed: {e}")
            if require_fingerprint:
                raise RuntimeError("账号稳定指纹加载失败，已停止创建浏览器上下文") from e

    if context_option_overrides:
        context_opts.update(context_option_overrides)

    if require_fingerprint and not fingerprint:
        raise RuntimeError("账号稳定指纹未生成，已停止创建浏览器上下文")

    if use_persistent_profile:
        profile_root = policy.get("persistent_profile_dir") or "browser_profiles"
        try:
            from config.conf import BASE_DIR

            profile_root_path = Path(profile_root)
            if not profile_root_path.is_absolute():
                profile_root_path = Path(BASE_DIR) / profile_root_path
        except Exception:
            profile_root_path = Path(profile_root)

        custom_manager = persistent_browser_manager
        if profile_root_path:
            try:
                custom_manager = persistent_browser_manager.__class__(profile_root_path)
            except Exception:
                custom_manager = persistent_browser_manager

        user_data_dir = custom_manager.get_user_data_dir(account_id, platform, user_id=user_id)
        context = await browser_launcher.launch_persistent_context(
            str(user_data_dir), **context_opts, **launch_opts
        )
        try:
            browser = context.browser()
        except Exception:
            browser = None
    else:
        if share_browser:
            if context_proxy is not None:
                context_opts.setdefault("proxy", context_proxy)
            browser = await browser_pool.acquire(launch_opts, context_proxy=context_opts.get("proxy"))
        else:
            browser = await browser_launcher.launch(**launch_opts)
        try:
            context = await browser.new_context(**context_opts)
        except BaseException:
            await browser.close()
            raise

    if fingerprint and enable_fingerprint_init_script:
        try:
            from myUtils.device_fingerprint import device_fingerprint_manager

            await context.add_init_script(device_fingerprint_manager.get_init_script(fingerprint))
        except Exception as e:
            logger.warning(f"[fp] add init failed: {e}")

    if apply_stealth and enable_stealth_init_script:
        try:
            await set_init_script(context)
        except Exception as e:
            logger.warning(f"[fp] stealth init failed: {e}")

    if (policy.get("tls_ja3") or {}).get("enabled"):
        logger.warning("[fp] tls_ja3 enabled in policy, but Playwright does not support JA3 spoofing.")

    return browser, context, fingerprint, policy
