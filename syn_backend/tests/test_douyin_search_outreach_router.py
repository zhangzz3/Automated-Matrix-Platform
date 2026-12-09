from fastapi import FastAPI
from fastapi.testclient import TestClient
from unittest.mock import AsyncMock, patch

from fastapi_app.api.v1.douyin_search_outreach.router import router


app = FastAPI()
app.include_router(router, prefix="/api/v1")


def test_create_search_outreach_task_route():
    expected = {"id": 9, "name": "关键词搜索引流", "status": "ready"}
    with patch(
        "fastapi_app.api.v1.douyin_search_outreach.router.douyin_search_outreach_service.create_task",
        return_value=expected,
    ) as create_mock:
        response = TestClient(app).post(
            "/api/v1/douyin-search-outreach/tasks",
            json={
                "name": "关键词搜索引流",
                "account_id": "douyin-account-1",
                "keywords": ["育儿"],
                "comment_templates": ["感谢分享"],
                "max_videos_per_keyword": 10,
                "send_count_per_run": 3,
                "daily_send_limit": 5,
            },
        )

    assert response.status_code == 200
    assert response.json()["data"]["task"] == expected
    assert create_mock.call_args.kwargs["send_count_per_run"] == 3


def test_create_search_outreach_task_route_accepts_image_template():
    expected = {"id": 10, "name": "图文搜索引流", "status": "ready"}
    with patch(
        "fastapi_app.api.v1.douyin_search_outreach.router.douyin_search_outreach_service.create_task",
        return_value=expected,
    ) as create_mock:
        response = TestClient(app).post(
            "/api/v1/douyin-search-outreach/tasks",
            json={
                "name": "图文搜索引流",
                "account_id": "douyin-account-1",
                "keywords": ["育儿"],
                "comment_templates": [
                    {"text": "这张图可以收藏参考。", "image_paths": ["C:/materials/comment.png"]}
                ],
            },
        )

    assert response.status_code == 200
    assert create_mock.call_args.kwargs["comment_templates"] == [
        {"text": "这张图可以收藏参考。", "image_paths": ["C:/materials/comment.png"]}
    ]


def test_start_search_outreach_task_route_returns_queued_run():
    expected = {"task": {"id": 9, "status": "queued"}, "run": {"id": 88, "status": "queued"}}
    with patch(
        "fastapi_app.api.v1.douyin_search_outreach.router.douyin_search_outreach_service.start_task",
        new=AsyncMock(return_value=expected),
    ) as start_mock:
        response = TestClient(app).post("/api/v1/douyin-search-outreach/tasks/9/runs")

    assert response.status_code == 200
    assert response.json()["data"]["run"]["id"] == 88
    start_mock.assert_awaited_once_with(9)


def test_stop_search_outreach_run_route():
    expected = {"id": 88, "status": "cancelled"}
    with patch(
        "fastapi_app.api.v1.douyin_search_outreach.router.douyin_search_outreach_service.stop_run",
        new=AsyncMock(return_value=expected),
    ) as stop_mock:
        response = TestClient(app).post("/api/v1/douyin-search-outreach/runs/88/stop")

    assert response.status_code == 200
    assert response.json()["data"]["run"] == expected
    stop_mock.assert_awaited_once_with(88)


def test_unknown_search_outreach_run_results_returns_404():
    with patch(
        "fastapi_app.api.v1.douyin_search_outreach.router.douyin_search_outreach_service.list_results",
        side_effect=ValueError("抖音搜索引流运行记录不存在"),
    ):
        response = TestClient(app).get("/api/v1/douyin-search-outreach/runs/999999/results")

    assert response.status_code == 404
    assert response.json()["detail"] == "抖音搜索引流运行记录不存在"
