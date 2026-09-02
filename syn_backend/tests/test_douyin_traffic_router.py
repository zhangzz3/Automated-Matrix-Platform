from fastapi import FastAPI
from fastapi.testclient import TestClient
from unittest.mock import AsyncMock, patch

from fastapi_app.api.v1.douyin_traffic.router import router


app = FastAPI()
app.include_router(router, prefix="/api/v1")


def test_create_traffic_task_route_accepts_image_template():
    expected = {"id": 8, "name": "图文引流", "status": "draft"}
    with patch(
        "fastapi_app.api.v1.douyin_traffic.router.douyin_traffic_reply_service.create_task",
        return_value=expected,
    ) as create_mock:
        response = TestClient(app).post(
            "/api/v1/douyin-traffic/tasks",
            json={
                "name": "图文引流",
                "account_id": "douyin-account-1",
                "keywords": ["育儿"],
                "comment_templates": [
                    {"text": "评论区见图文补充。", "image_paths": ["C:/materials/reply.webp"]}
                ],
            },
        )

    assert response.status_code == 200
    assert create_mock.call_args.kwargs["comment_templates"] == [
        {"text": "评论区见图文补充。", "image_paths": ["C:/materials/reply.webp"]}
    ]


def test_collect_comments_route_validates_and_returns_result():
    expected = {
        "task": {"id": 7, "status": "ready"},
        "videos_requested": 1,
        "videos_processed": 1,
        "comments_collected": 2,
        "matched_count": 1,
        "excluded_count": 1,
        "errors": [],
        "comments": {"total": 2, "items": []},
    }
    with patch(
        "fastapi_app.api.v1.douyin_traffic.router.douyin_traffic_reply_service.collect_comments",
        new=AsyncMock(return_value=expected),
    ) as collect_mock:
        response = TestClient(app).post(
            "/api/v1/douyin-traffic/tasks/7/comments/collect",
            json={"video_ids": [11], "limit": 20},
        )

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert response.json()["data"]["comments_collected"] == 2
    collect_mock.assert_awaited_once_with(7, video_ids=[11], limit=20)


def test_list_comments_route_returns_items():
    expected = {"total": 1, "items": [{"id": 1, "filter_status": "matched"}]}
    with patch(
        "fastapi_app.api.v1.douyin_traffic.router.douyin_traffic_reply_service.list_comments",
        return_value=expected,
    ) as list_mock:
        response = TestClient(app).get(
            "/api/v1/douyin-traffic/tasks/7/comments?status=matched&limit=50",
        )

    assert response.status_code == 200
    assert response.json()["data"] == expected
    list_mock.assert_called_once_with(7, status="matched", limit=50)


def test_analyze_comments_route_passes_selected_ids_and_force():
    expected = {
        "task": {"id": 7, "status": "ready"},
        "requested_count": 2,
        "analyzed_count": 2,
        "failed_count": 0,
        "errors": [],
        "comments": {"total": 2, "items": []},
    }
    with patch(
        "fastapi_app.api.v1.douyin_traffic.router.douyin_traffic_reply_service.analyze_comments",
        new=AsyncMock(return_value=expected),
    ) as analyze_mock:
        response = TestClient(app).post(
            "/api/v1/douyin-traffic/tasks/7/comments/analyze",
            json={"comment_ids": [101, 102], "force": True},
        )

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert response.json()["data"]["analyzed_count"] == 2
    analyze_mock.assert_awaited_once_with(7, comment_ids=[101, 102], force=True)


def test_update_comment_draft_route_saves_manual_draft():
    expected = {"id": 101, "ai_status": "manual_review", "ai_reply": "参考作品中的步骤。"}
    with patch(
        "fastapi_app.api.v1.douyin_traffic.router.douyin_traffic_reply_service.update_comment_draft",
        return_value=expected,
    ) as update_mock:
        response = TestClient(app).patch(
            "/api/v1/douyin-traffic/tasks/7/comments/101/draft",
            json={"reply_text": "参考作品中的步骤。"},
        )

    assert response.status_code == 200
    assert response.json()["data"]["comment"]["ai_status"] == "manual_review"
    update_mock.assert_called_once_with(7, 101, "参考作品中的步骤。")


def test_queue_comment_reply_route_passes_draft():
    expected = {"job": {"id": 301, "status": "queued"}, "deduplicated": False}
    with patch(
        "fastapi_app.api.v1.douyin_traffic.router.douyin_traffic_reply_service.queue_comment_reply",
        return_value=expected,
    ) as queue_mock:
        response = TestClient(app).post(
            "/api/v1/douyin-traffic/tasks/7/comments/101/reply/queue",
            json={"reply_text": "参考作品中的步骤。"},
        )

    assert response.status_code == 200
    assert response.json()["data"]["job"]["status"] == "queued"
    queue_mock.assert_called_once_with(7, 101, "参考作品中的步骤。")


def test_send_comment_reply_job_route_awaits_sender():
    expected = {"sent": True, "job": {"id": 301, "status": "sent"}}
    with patch(
        "fastapi_app.api.v1.douyin_traffic.router.douyin_traffic_reply_service.send_comment_reply_job",
        new=AsyncMock(return_value=expected),
    ) as send_mock:
        response = TestClient(app).post(
            "/api/v1/douyin-traffic/comment-reply-jobs/301/send",
        )

    assert response.status_code == 200
    assert response.json()["data"]["sent"] is True
    send_mock.assert_awaited_once_with(301)


def test_skip_comment_reply_job_route_returns_skipped_job():
    expected = {"id": 301, "status": "skipped"}
    with patch(
        "fastapi_app.api.v1.douyin_traffic.router.douyin_traffic_reply_service.skip_comment_reply_job",
        return_value=expected,
    ) as skip_mock:
        response = TestClient(app).post(
            "/api/v1/douyin-traffic/comment-reply-jobs/301/skip",
        )

    assert response.status_code == 200
    assert response.json()["data"]["job"]["status"] == "skipped"
    skip_mock.assert_called_once_with(301)


def test_skip_comment_reply_job_route_returns_conflict_for_sending_status():
    with patch(
        "fastapi_app.api.v1.douyin_traffic.router.douyin_traffic_reply_service.skip_comment_reply_job",
        side_effect=ValueError("当前回复任务状态为 sending，不能跳过"),
    ):
        response = TestClient(app).post(
            "/api/v1/douyin-traffic/comment-reply-jobs/301/skip",
        )

    assert response.status_code == 409
    assert "sending" in response.json()["detail"]


def test_skip_outbound_comment_job_route_returns_conflict_for_sending_status():
    with patch(
        "fastapi_app.api.v1.douyin_traffic.router.douyin_traffic_reply_service.skip_job",
        side_effect=ValueError("当前引流评论任务状态为 sending，不能跳过"),
    ):
        response = TestClient(app).post(
            "/api/v1/douyin-traffic/jobs/302/skip",
        )

    assert response.status_code == 409
    assert "sending" in response.json()["detail"]
