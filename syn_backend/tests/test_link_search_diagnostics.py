from datetime import datetime, timedelta
from pathlib import Path
from zipfile import ZipFile

from fastapi_app.services.link_search_diagnostics import diagnostic_error_signals, read_run_log


def test_run_log_reads_rotated_comment_stages_and_keeps_only_shareable_fields(tmp_path: Path):
    timestamp = datetime(2026, 11, 6, 19, 4, 33).astimezone()
    stamp = timestamp.strftime("%Y-%m-%d %H:%M:%S")
    comment = f"{stamp} | INFO     | fastapi_app.api.v1.account_warmup.router:send:10 - [AccountWarmup] Douyin comment"
    log_path = tmp_path / "fastapi_app.log"
    member = "fastapi_app.2026-11-05_13-00-00_123456.log"
    with ZipFile(tmp_path / f"{member}.zip", "w") as archive:
        archive.writestr(member, "\n".join([
            f"{comment} stage record=link_search_7_13 stage=publish_response http_status=200 status_code=17 cid_present=False token=fake-secret",
            f"{comment} stage record=link_search_70_13 stage=publish_click_sent",
            f"{comment} stage record=link_search_7_130 stage=publish_click_sent",
            f"{comment} publish capture failed record=link_search_7_13: Target page, context or browser has been closed Authorization: Bearer fake-secret",
        ]))
    log_path.write_text(
        f"2026-11-07 19:04:33{comment[19:]} stage record=link_search_7_13 stage=editor_found found=True\n",
        encoding="utf-8",
    )

    result = read_run_log(log_path, 7, {13}, timestamp.isoformat(), (timestamp + timedelta(seconds=30)).isoformat())

    assert result == {
        "status": "ok",
        "entries": [
            f"{stamp} INFO 条目 #13 publish_response http_status=200 status_code=17 cid_present=False",
            f"{stamp} INFO 条目 #13 publish capture failed Target page, context or browser has been closed",
        ],
        "partial": False,
        "truncated": False,
    }


def test_diagnostic_details_keep_browser_error_codes_without_urls_or_headers():
    assert diagnostic_error_signals(
        "Page.goto: net::ERR_PROXY_CONNECTION_FAILED at http://user:fake-secret@example.test\n"
        "Cookie: fake-cookie\nTimeout 45000ms exceeded."
    ) == ["net::ERR_PROXY_CONNECTION_FAILED", "Timeout 45000ms exceeded"]


def test_run_log_includes_close_events_without_exporting_unrecognized_fields(tmp_path: Path):
    timestamp = datetime(2026, 11, 6, 19, 4, 33).astimezone()
    stamp = timestamp.strftime("%Y-%m-%d %H:%M:%S")
    log_path = tmp_path / "fastapi_app.log"
    prefix = f"{stamp} | INFO     | fastapi_app.services.douyin_link_search_service:log_lifecycle:10 - [DouyinLinkSearch] lifecycle"
    log_path.write_text("\n".join([
        f"{prefix} run=7 result=13 event=page_closed",
        f"{prefix} run=7 result=13 event=browser_disconnected",
        f"{prefix} run=7 result=13 event=comment_result_failed",
        f"{prefix} run=7 result=13 event=app_result_page_cleanup_requested",
        f"{prefix} run=7 result=0 event=app_account_cleanup_requested",
        f"{prefix} run=70 result=13 event=context_closed",
        f"{prefix} run=7 result=14 event=context_closed",
        f"{prefix} run=7 result=13 event=fake_secret",
    ]), encoding="utf-8")

    result = read_run_log(log_path, 7, {13}, timestamp.isoformat(), timestamp.isoformat())

    assert result["entries"] == [
        f"{stamp} INFO 条目 #13 page_closed",
        f"{stamp} INFO 条目 #13 browser_disconnected",
        f"{stamp} INFO 条目 #13 comment_result_failed",
        f"{stamp} INFO 条目 #13 app_result_page_cleanup_requested",
        f"{stamp} INFO 运行 app_account_cleanup_requested",
    ]


def test_run_log_marks_unavailable_when_log_files_are_absent(tmp_path: Path):
    report = read_run_log(
        tmp_path / "fastapi_app.log", 7, {13},
        "2026-11-06T19:04:33+08:00", "2026-11-06T19:05:16+08:00",
    )
    assert report["status"] == "unavailable"
    assert report["entries"] == []
