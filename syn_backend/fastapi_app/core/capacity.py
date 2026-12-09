"""按机器资源计算安全的并发额度（实测驱动）。

设计原则
--------
数字必须能被解释，且尽量贴近这台机器上正在发生的事实，而不是拍脑袋的常数。

计算
----
1. 每账号预算 = 实测值（优先）或模式默认值：

   ``观察值 = chrome 进程总 RSS ÷ 当前活跃账号数``（每 30 秒采样，EMA 平滑）
   ``预算  = max(观察值 × 1.25, 模式下限)``

   共享浏览器模式一个 Chromium 承载多个 context，实测约 267 MB/账号；
   独立浏览器模式每账号一套进程，实测约 411 MB/账号。
   全局额度冷启动下限为 600 MB，保证独立发布浏览器得到安全预算。
   共享养号的观测值仍会记录，但不会把全局下限降到 600 MB 以下。

2. 可用额度 = 可用内存 − 产品自身预留（Electron 界面 + 后端 + Redis，默认 1 GB）。
   只看可用内存，不看总内存——这台机器还会跑别的软件。

3. 建议并发 = 可用额度 ÷ 每账号预算，夹在 [1, 硬上限]。

CPU 不参与计算：实测加载期 0.31 核/账号（共享）、0.49 核/账号（独立），
12 核能撑 24~38 个，永远不是先饱和的那个。真正的瓶颈是内存。

环境变量
--------
- ``SYNAPSE_MEMORY_PER_ACCOUNT_MB``   强制指定每账号预算（跳过实测）
- ``SYNAPSE_MEMORY_RESERVED_MB``      产品自身预留（默认 1024）
- ``SYNAPSE_MAX_CONCURRENT_ACCOUNTS`` 硬上限（默认 20）
- ``SYNAPSE_CAPACITY_PROBE_FILE``     本机测速结果文件路径
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from threading import Lock
from typing import Any, Dict, Optional, Tuple

try:
    from loguru import logger
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger(__name__)

# 全局并发额度必须覆盖独立发布浏览器。共享养号的实测值只作为观测信息，
# 不能降低发布任务使用的安全下限。
GLOBAL_FLOOR_MB = 600
SHARED_FLOOR_MB = GLOBAL_FLOOR_MB
ISOLATED_FLOOR_MB = GLOBAL_FLOOR_MB
# 观察值的波动余量：页面播放视频时内存会涨
OBSERVE_SAFETY = 1.25
# 产品自身占用（Electron 界面 + Python 后端 + Redis）
DEFAULT_RESERVED_MB = 1024
DEFAULT_HARD_CAP = 20
# EMA 平滑系数
EMA_ALPHA = 0.3
# 观察值有效期
OBSERVE_TTL_SECONDS = 600
# 上调防抖：连续这么久都允许才上调
INCREASE_HOLD_SECONDS = 60
# 测速结果有效期
PROBE_TTL_SECONDS = 7 * 24 * 3600

_STATE: Dict[str, Any] = {
    "observed_mb": None,
    "observed_at": 0.0,
    "observed_units": 0,
    "value": None,
    "increase_since": None,
    "last_hard_cap": None,
}
_lock = Lock()


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, default)))
    except Exception:
        return default


def _shared_browser() -> bool:
    return os.getenv("SYNAPSE_SHARED_BROWSER", "0").strip().lower() in {"1", "true", "yes", "on"}


def _browser_exe() -> str:
    configured = os.getenv("SYNAPSE_BROWSER_EXE", "").strip()
    if configured and Path(configured).is_file():
        return str(Path(configured).resolve()).lower()
    try:
        from config.conf import LOCAL_CHROME_PATH

        if LOCAL_CHROME_PATH and Path(str(LOCAL_CHROME_PATH)).is_file():
            return str(Path(str(LOCAL_CHROME_PATH)).resolve()).lower()
    except Exception:
        pass
    return ""


def floor_mb() -> int:
    return GLOBAL_FLOOR_MB


def reserved_mb() -> int:
    return _env_int("SYNAPSE_MEMORY_RESERVED_MB", DEFAULT_RESERVED_MB)


def hard_cap() -> int:
    return _env_int("SYNAPSE_MAX_CONCURRENT_ACCOUNTS", DEFAULT_HARD_CAP)


def probe_file() -> Path:
    explicit = os.getenv("SYNAPSE_CAPACITY_PROBE_FILE")
    if explicit:
        return Path(explicit)
    backend_root = Path(__file__).resolve().parents[2]
    return backend_root / "data" / "capacity_probe.json"


def _memory_mb() -> Tuple[int, int]:
    try:
        import psutil

        info = psutil.virtual_memory()
        return int(info.total / 1024 / 1024), int(info.available / 1024 / 1024)
    except Exception as exc:
        logger.warning(f"[Capacity] Cannot read memory info: {exc}")
        return 0, 0


def _chrome_rss_mb() -> float:
    """本产品使用的 Chromium 总 RSS（按可执行文件过滤，不误算客户自己的 Chrome）。"""
    try:
        import psutil
    except Exception:
        return 0.0
    target = _browser_exe().lower()
    total = 0
    for process in psutil.process_iter(["exe", "name", "memory_info"]):
        try:
            exe = (process.info.get("exe") or "").lower()
            name = (process.info.get("name") or "").lower()
            if target:
                if exe != target:
                    continue
            elif name != "chrome.exe":
                continue
            total += getattr(process.info.get("memory_info"), "rss", 0) or 0
        except Exception:
            continue
    return total / 1024 / 1024


def _active_units() -> int:
    """当前活跃账号数：优先用浏览器池的租约数，退化为主进程数量。"""
    try:
        from myUtils.browser_pool import browser_pool

        refs = sum(browser_pool.stats().get("refs", {}).values())
        if refs > 0:
            return int(refs)
    except Exception:
        pass
    # 独立模式：每个浏览器主进程 ≈ 一个账号
    try:
        import psutil

        target = _browser_exe().lower()
        mains = 0
        for process in psutil.process_iter(["exe", "name", "cmdline"]):
            try:
                exe = (process.info.get("exe") or "").lower()
                name = (process.info.get("name") or "").lower()
                if (target and exe != target) or (not target and name != "chrome.exe"):
                    continue
                cmdline = process.info.get("cmdline") or []
                if any(str(arg).startswith("--type=") for arg in cmdline):
                    continue
                mains += 1
            except Exception:
                continue
        return mains
    except Exception:
        return 0


def sample(active_accounts: Optional[int] = None) -> Optional[float]:
    """采样一次，更新实测每账号内存（EMA）。返回观察值（MB）。"""
    units = active_accounts if active_accounts is not None else _active_units()
    if units <= 0:
        return None
    rss = _chrome_rss_mb()
    if rss <= 0:
        return None
    observed = rss / units
    # 合理区间之外的观察值（比如刚启动还没加载页面）不采信
    if observed < 80 or observed > 2000:
        return None
    with _lock:
        previous = _STATE["observed_mb"]
        value = observed if previous is None else previous * (1 - EMA_ALPHA) + observed * EMA_ALPHA
        _STATE.update(observed_mb=value, observed_at=time.time(), observed_units=units)
        return value


def _observed() -> Optional[float]:
    with _lock:
        value = _STATE["observed_mb"]
        at = _STATE["observed_at"]
    if value is None or time.time() - at > OBSERVE_TTL_SECONDS:
        return None
    return float(value)


def _probe_budget() -> Optional[Dict[str, Any]]:
    """读取本机测速结果（若新鲜且与当前模式一致）。"""
    path = probe_file()
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    if time.time() - float(data.get("measured_at") or 0) > PROBE_TTL_SECONDS:
        return None
    if bool(data.get("shared_browser")) != _shared_browser():
        return None
    per_account = float(data.get("per_account_mb") or 0)
    if per_account <= 0:
        return None
    return data


def per_account_budget_mb() -> Tuple[int, str]:
    """返回 (每账号预算 MB, 来源说明)。"""
    explicit = os.getenv("SYNAPSE_MEMORY_PER_ACCOUNT_MB")
    if explicit:
        return _env_int("SYNAPSE_MEMORY_PER_ACCOUNT_MB", floor_mb()), "env"
    probe = _probe_budget()
    if probe:
        measured = float(probe["per_account_mb"])
        budget = int(max(floor_mb(), measured * OBSERVE_SAFETY))
        return budget, "probe" if budget == int(measured * OBSERVE_SAFETY) else "probe_safe_floor"
    observed = _observed()
    if observed:
        budget = int(max(floor_mb(), observed * OBSERVE_SAFETY))
        return budget, "measured" if budget == int(observed * OBSERVE_SAFETY) else "measured_safe_floor"
    return floor_mb(), "default"


def evaluate() -> Dict[str, Any]:
    total, available = _memory_mb()
    budget, source = per_account_budget_mb()
    reserve = reserved_mb()
    cap = hard_cap()

    usable = max(0, available - reserve) if total > 0 else 0
    raw = int(usable / max(1, budget)) if usable > 0 else 0
    value = max(1, min(raw, cap))

    if total <= 0:
        limited_by = "unknown"
    elif usable <= 0:
        limited_by = "available_memory"
    elif raw > cap:
        limited_by = "hard_cap"
    else:
        limited_by = "available_memory" if available - reserve < total * 0.5 else "memory"

    return {
        "total_mb": total,
        "available_mb": available,
        "reserved_mb": reserve,
        "usable_mb": usable,
        "per_account_mb": budget,
        "budget_source": source,
        "observed_per_account_mb": round(_observed() or 0, 1) or None,
        "floor_mb": floor_mb(),
        "hard_cap": cap,
        "raw_recommendation": raw,
        "recommended_concurrent_accounts": value,
        "limited_by": limited_by,
        "shared_browser": _shared_browser(),
        "probe_at": (_probe_budget() or {}).get("measured_at"),
    }


def recommended_concurrent_accounts() -> int:
    return _recommend(evaluate()["recommended_concurrent_accounts"])


def _recommend(calculated: int) -> int:
    """下调立即生效；上调需要连续 INCREASE_HOLD_SECONDS 都允许，避免抖动。"""
    now = time.monotonic()
    with _lock:
        cached = _STATE["value"]
        since = _STATE["increase_since"]
        if cached is None or calculated <= cached or (
            since is not None and now - since >= INCREASE_HOLD_SECONDS
        ):
            _STATE.update(value=calculated, increase_since=None)
        elif since is None:
            _STATE["increase_since"] = now
        return int(_STATE["value"])


def describe() -> Dict[str, Any]:
    result = evaluate()
    result["recommended_concurrent_accounts"] = _recommend(result["recommended_concurrent_accounts"])
    return result


def save_probe(per_account_mb: float, samples: int, note: str = "") -> Dict[str, Any]:
    """保存本机测速结果。"""
    data = {
        "per_account_mb": round(float(per_account_mb), 1),
        "samples": int(samples),
        "shared_browser": _shared_browser(),
        "total_mb": _memory_mb()[0],
        "note": note,
        "measured_at": time.time(),
    }
    path = probe_file()
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        temporary.write_text(payload, encoding="utf-8")
        temporary.replace(path)
    logger.info(f"[Capacity] Probe saved: {data}")
    return data


def reset_cache() -> None:
    with _lock:
        _STATE.update(value=None, increase_since=None, observed_mb=None, observed_at=0.0)
