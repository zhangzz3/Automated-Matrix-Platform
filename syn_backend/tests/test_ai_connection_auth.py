"""Provider-auth failures must not masquerade as application-login failures."""
import importlib
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

api = importlib.import_module("fastapi_app.api.v1.ai.router")


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_status", [401, 403])
@pytest.mark.parametrize("service_type,base_url", [
    ("comment_reply_text", "https://provider.example/v1"),
    ("comment_reply_vision", "https://provider.example/v1"),
    ("chat", "https://provider.example/v1"),
    ("cover_generation", "https://provider.example/v1"),
    ("speech_recognition", "https://provider.example/v1"),
    ("video_generation", "https://api.runwayml.com/v1"),
    ("tikhub", "https://provider.example"),
])
async def test_provider_auth_error_is_not_system_auth_error(monkeypatch, service_type, base_url, provider_status):
    response = httpx.Response(provider_status, json={"error": {"message": "Test API key invalid"}})
    # Only upstream calls are replaced; the route is exercised over ASGI HTTP.
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(return_value=response))
    monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(return_value=response))
    app = FastAPI()
    app.include_router(api.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await client.request("POST", "/ai/test-connection", json={
            "service_type": service_type,
            "provider": "openai_compatible",
            "base_url": base_url,
            "api_key": "test-only-key",
            "model_name": "test-model",
        })
    assert result.status_code == 502
    assert "模型提供商鉴权失败" in result.json()["detail"]
    assert str(provider_status) in result.json()["detail"]


@pytest.mark.asyncio
async def test_successful_text_connection_contract_is_unchanged(monkeypatch):
    post = AsyncMock(return_value=httpx.Response(200, json={"choices": [{"message": {"content": "Test OK"}}]}))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    result = await api.test_model_connection(api.TestConnectionRequest(
        service_type="comment_reply_text", provider="openai_compatible",
        base_url="https://provider.example/v1", api_key="test-only-key", model_name="test-model",
    ))
    assert result["connected"] is True
    assert result["response_preview"] == "Test OK"
    assert post.await_args.args[0] == "https://provider.example/v1/chat/completions"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_status", [400, 404, 429, 500])
async def test_non_auth_provider_errors_keep_their_existing_status(monkeypatch, provider_status):
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(return_value=httpx.Response(provider_status, text="Test error")))
    with pytest.raises(api.HTTPException) as caught:
        await api.test_model_connection(api.TestConnectionRequest(
            service_type="comment_reply_text", provider="openai_compatible",
            base_url="https://provider.example/v1", api_key="test-only-key", model_name="test-model",
        ))
    assert caught.value.status_code == provider_status


@pytest.mark.asyncio
async def test_missing_configuration_is_still_a_validation_error():
    with pytest.raises(api.HTTPException) as caught:
        await api.test_model_connection(api.TestConnectionRequest(
            service_type="comment_reply_text", provider="openai_compatible", api_key="test-only-key",
        ))
    assert caught.value.status_code == 400
