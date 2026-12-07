"""Extract shareable, run-scoped evidence from the backend log."""

import re
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from zipfile import BadZipFile, ZipFile


MAX_EVENTS = 120
MAX_ARCHIVES = 6
_HEADER = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \| (INFO|WARNING|ERROR|CRITICAL)\s*\| "
    r"([\w.]+):\w+:\d+ - (.*)$"
)
_STAGE = re.compile(r"^\[AccountWarmup\] Douyin comment stage record=link_search_(\d+)_(\d+) stage=([a-z_]+)(?: (.*))?$")
_SAFE_FIELDS = re.compile(
    r"(?<!\S)(found|activated|success|requested|selected|preview_attached|clicked|"
    r"response_count|after_verification|http_status|status_code|cid_present)"
    r"=(True|False|None|-?\d{1,9})(?=\s|$)"
)
_STAGES = {
    "editor_activated", "editor_found", "text_filled", "send_button_found",
    "publish_click_sent", "verification_completed", "publish_request_seen",
    "publish_response", "pre_send_target_mismatch", "target_video_mismatch",
    "comment_images_missing", "comment_images_uploaded", "comment_file_chooser_failed",
    "comment_image_input_not_found", "comment_image_upload_failed",
}
_COMMENT_MESSAGES = (
    "editor not found", "editor fill verification failed", "image upload failed",
    "send button not found", "verification required", "publish response unreadable",
    "publish rejected", "captured", "publish capture failed",
)
_LIFECYCLE = {
    "page_closed", "page_crashed", "context_closed", "browser_disconnected", "comment_result_failed",
    "app_result_page_cleanup_requested", "app_account_cleanup_requested",
    "app_kept_browser_cleanup_requested",
}


def diagnostic_error_signals(error: str | None) -> list[str]:
    """Keep recognizable technical details without returning exception text."""
    if not error:
        return []
    signals = []
    for phrase in (
        "未收到抖音评论最终发布响应", "抖音评论图片上传失败，未点击发送",
        "评论区未加载完成", "打开的页面与目标视频不一致", "视频加载失败或超时",
        "抖音评论未完成，未能确认评论已经发送", "等待人工验证时浏览器页面被关闭",
        "服务重启导致任务中断", "未执行（任务提前结束）", "Target page, context or browser has been closed",
    ):
        if phrase in error:
            signals.append(phrase)
    signals.extend(sorted(set(re.findall(r"\b(?:net::ERR_[A-Z_]{1,55}|TimeoutError)\b", error)))[:6])
    timeout = re.search(r"\bTimeout (\d{1,7})ms exceeded\b", error)
    if timeout:
        signals.append(f"Timeout {timeout[1]}ms exceeded")
    return signals


def _event(line: str, run_id: int, result_ids: set[int], window: tuple[str, str]) -> str | None:
    header = _HEADER.match(line)
    if not header:
        return None
    stamp, level, module, message = header.groups()
    if not window[0] <= stamp <= window[1]:
        return None
    prefix = f"{stamp} {level}"
    if module == "fastapi_app.api.v1.account_warmup.router":
        stage = _STAGE.fullmatch(message)
        if stage:
            run, result, name, details = stage.groups()
            if int(run) != run_id or int(result) not in result_ids or name not in _STAGES:
                return None
            details = details or ""
            field_text, _, error_text = details.partition("error=")
            fields = [f"{key}={value}" for key, value in _SAFE_FIELDS.findall(field_text)]
            return " ".join([f"{prefix} 条目 #{result} {name}", *fields, *diagnostic_error_signals(error_text)])
        for label in _COMMENT_MESSAGES:
            match = re.match(
                rf"^\[AccountWarmup\] Douyin comment {re.escape(label)} record=link_search_{run_id}_(\d+)(?=\s|:|$)",
                message,
            )
            if match and int(match[1]) in result_ids:
                suffix = message[match.end():]
                fields = []
                if label in {"publish rejected", "publish response unreadable"}:
                    fields = [f"{key}={value}" for key, value in _SAFE_FIELDS.findall(suffix.split(" error=", 1)[0])]
                return " ".join([f"{prefix} 条目 #{match[1]} {label}", *fields, *diagnostic_error_signals(suffix)])
    if module == "fastapi_app.services.douyin_link_search_service":
        lifecycle = re.fullmatch(rf"\[DouyinLinkSearch\] lifecycle run={run_id} result=(\d+) event=([a-z_]+)", message)
        if lifecycle and lifecycle[2] in _LIFECYCLE:
            result_id = int(lifecycle[1])
            if result_id in result_ids or result_id == 0:
                scope = f"条目 #{result_id}" if result_id else "运行"
                return f"{prefix} {scope} {lifecycle[2]}"
        opened = re.match(rf"^\[DouyinLinkSearch\] open link run={run_id} result=(\d+)(?=\s|$)", message)
        if opened and int(opened[1]) in result_ids:
            return f"{prefix} 条目 #{opened[1]} 开始打开作品"
        failure = re.match(
            rf"^\[DouyinLinkSearch\] (?:account=\S+ )?run={run_id} (?:aborted|failed):\s*(.*)",
            message,
        )
        if failure:
            details = " · ".join(diagnostic_error_signals(failure[1]))
            return f"{prefix} 运行或账号执行异常" + (f" · {details}" if details else "")
    return None


def read_run_log(
    log_path: Path, run_id: int, result_ids: set[int], started_at: str, finished_at: str | None,
) -> dict:
    try:
        # Loguru writes local wall-clock timestamps. Include the two boundary seconds.
        start = datetime.fromisoformat(started_at).astimezone()
        end = datetime.fromisoformat(finished_at).astimezone() if finished_at else datetime.now().astimezone()
    except (TypeError, ValueError):
        return {"status": "invalid_time", "entries": [], "partial": False, "truncated": False}
    window = (
        (start - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S"),
        (end + timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S"),
    )
    events: deque[str] = deque(maxlen=MAX_EVENTS)
    truncated = False
    read_failed = False
    read_any = False
    rotation_pattern = re.compile(
        rf"^{re.escape(log_path.stem)}\.(\d{{4}}-\d{{2}}-\d{{2}}_\d{{2}}-\d{{2}}-\d{{2}}_\d+)\.log(?:\.zip)?$"
    )
    archives = sorted(
        (p for p in log_path.parent.glob(f"{log_path.stem}.*.log*") if rotation_pattern.fullmatch(p.name)),
        key=lambda p: p.name,
    )
    # Each archive's name records its opening time, so start with the archive
    # preceding the run. Including one before it also covers rotation boundaries.
    start_key = window[0].replace(" ", "_").replace(":", "-")
    end_key = window[1].replace(" ", "_").replace(":", "-")
    earlier = [p for p in archives if rotation_pattern.fullmatch(p.name)[1][:19] <= start_key]
    overlapping = [
        p for p in archives if start_key < rotation_pattern.fullmatch(p.name)[1][:19] <= end_key
    ]
    selected = earlier[-2:] + overlapping
    scan_partial = len(selected) > MAX_ARCHIVES

    def scan(stream) -> None:
        nonlocal truncated, read_any
        read_any = True
        for raw in stream:
            stamp = raw[:19].decode("ascii", errors="ignore")
            if not window[0] <= stamp <= window[1]:
                continue
            event = _event(raw.decode("utf-8", errors="replace").rstrip(), run_id, result_ids, window)
            if event:
                truncated = truncated or len(events) == MAX_EVENTS
                events.append(event)

    for path in [*selected[-MAX_ARCHIVES:], log_path]:
        if not path.is_file() or path.is_symlink():
            continue
        try:
            if path.suffix == ".zip":
                with ZipFile(path) as archive, archive.open(path.name.removesuffix(".zip")) as stream:
                    scan(stream)
            else:
                with path.open("rb") as stream:
                    scan(stream)
        except (OSError, BadZipFile, KeyError, RuntimeError):
            read_failed = True

    return {
        "status": "ok" if events else "unavailable" if not read_any or read_failed else "no_match",
        "entries": list(events),
        "partial": scan_partial or read_failed,
        "truncated": truncated,
    }
