from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from fastapi_app.services.ip_pool_service import get_ip_pool_service


def _normalize_ref(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return Path(text).name.lower()
    except Exception:
        return text.lower()


def _find_account_by_cookie_ref(account_file: str, platform: Optional[str] = None) -> Optional[Dict[str, Any]]:
    from myUtils.cookie_manager import cookie_manager

    ref_name = _normalize_ref(account_file)
    if not ref_name:
        return None

    platform_key = str(platform or "").strip().lower()
    for account in cookie_manager.list_flat_accounts():
        cookie_ref = _normalize_ref(account.get("cookie_file") or account.get("filePath"))
        if not cookie_ref:
            continue
        if cookie_ref == ref_name:
            if platform_key and str(account.get("platform") or "").strip().lower() not in {platform_key}:
                continue
            return account
    return None


def resolve_account_network(
    account_id: Optional[str] = None,
    *,
    account_file: Optional[str] = None,
    platform: Optional[str] = None,
    target_host: Optional[str] = None,
    target_port: int = 443,
    ip_service: Any = None,
) -> Dict[str, Any]:
    """
    Resolve the account-bound network policy.

    Bound proxy accounts must use the proxy from the IP pool.
    Direct-bound and unbound accounts stay on local network.
    """
    resolved_account_id = str(account_id or "").strip()
    account = None

    if resolved_account_id:
        from myUtils.cookie_manager import cookie_manager

        account = cookie_manager.get_account_by_id(resolved_account_id)

    if not account and account_file:
        account = _find_account_by_cookie_ref(account_file, platform=platform)
        if account and not resolved_account_id:
            resolved_account_id = str(account.get("account_id") or "").strip()

    if not resolved_account_id:
        return {
            "account_id": "",
            "mode": "unbound_direct",
            "ip_id": "",
            "proxy": None,
            "disable_proxy": True,
            "expected_outbound_ip": "",
            "description": "账号未绑定代理，使用本机直连",
        }

    ip_service = ip_service or get_ip_pool_service()
    bound_ip = ip_service.get_ip_for_account(resolved_account_id)
    if not bound_ip:
        return {
            "account_id": resolved_account_id,
            "mode": "unbound_direct",
            "ip_id": "",
            "proxy": None,
            "disable_proxy": True,
            "expected_outbound_ip": "",
            "description": "账号未绑定代理，使用本机直连",
        }

    protocol = str(getattr(bound_ip.protocol, "value", bound_ip.protocol) or "").strip().lower()
    if protocol == "direct":
        return {
            "account_id": resolved_account_id,
            "mode": "bound_direct",
            "ip_id": str(getattr(bound_ip, "id", "") or ""),
            "proxy": None,
            "disable_proxy": True,
            "expected_outbound_ip": "",
            "description": "该账号已明确绑定本机直连",
        }

    status = str(getattr(bound_ip.status, "value", bound_ip.status) or "").strip().lower()
    if status not in {"available", "in_use"}:
        raise RuntimeError(f"账号绑定的代理状态为{status}，已停止以防止改用本机直连")

    if target_host:
        proxy = ip_service.get_playwright_proxy_config(
            bound_ip,
            target_host=target_host,
            target_port=target_port,
        )
    else:
        proxy = ip_service.get_playwright_proxy_config(bound_ip)
    if not proxy or not str(proxy.get("server") or "").strip():
        raise RuntimeError("账号绑定的代理配置不完整，已停止以防止改用本机直连")

    return {
        "account_id": resolved_account_id,
        "mode": "bound_proxy",
        "ip_id": str(getattr(bound_ip, "id", "") or ""),
        "proxy": proxy,
        "disable_proxy": False,
        "expected_outbound_ip": str(getattr(bound_ip, "outbound_ip", "") or "").strip(),
        "description": (
            f"该账号已绑定代理 {protocol}://"
            f"{getattr(bound_ip, 'ip', '')}:{getattr(bound_ip, 'port', '')}"
        ),
    }


__all__ = ["resolve_account_network"]
