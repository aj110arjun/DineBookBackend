"""AI support degrades gracefully when Ollama is down, slow or misbehaving."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.models.user import UserRole
from app.services.ollama_service import OllamaService, OllamaServiceError
from tests.factories import auth_headers, make_user


def service_with(handler) -> OllamaService:
    service = OllamaService()
    service.client = httpx.AsyncClient(base_url="http://ollama.test", transport=httpx.MockTransport(handler))
    return service


def run(coro):
    return asyncio.run(coro)


def test_unreachable_server_raises_service_error_quickly():
    service = OllamaService()  # OLLAMA_BASE_URL points at a closed local port in tests
    try:
        with pytest.raises(OllamaServiceError):
            run(asyncio.wait_for(service.chat([{"role": "user", "content": "hi"}]), timeout=10))
        assert run(service.available()) is False
    finally:
        run(service.close())


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, json={"error": "model crashed"}),
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json={"message": {"content": "   "}}),
        httpx.Response(200, json={"message": {"content": "<think>secret reasoning</think>"}}),
        httpx.Response(200, content=b"x" * 70_000),
    ],
)
def test_bad_model_responses_become_service_errors(response):
    service = service_with(lambda request: response)
    with pytest.raises(OllamaServiceError):
        run(service.chat([{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]))


def test_slow_model_hits_the_total_timeout(monkeypatch):
    from app.core.config import settings

    async def slow(request):
        await asyncio.sleep(5)
        return httpx.Response(200, json={"message": {"content": "late"}})

    monkeypatch.setattr(settings, "ollama_timeout_seconds", 1)
    service = service_with(slow)
    with pytest.raises(OllamaServiceError):
        run(service.chat([{"role": "user", "content": "hi"}]))


def test_oversized_context_is_refused_before_calling_the_model():
    calls = []
    service = service_with(lambda request: calls.append(request) or httpx.Response(200, json={}))
    with pytest.raises(OllamaServiceError):
        run(service.chat([{"role": "user", "content": "x" * 50_000}]))
    assert calls == []


def test_customer_chat_endpoint_returns_a_friendly_error_not_500(client, db):
    customer = make_user(db, UserRole.CUSTOMER)
    response = client.post(
        "/api/customer/ai/chat", json={"message": "Where is my booking?"}, headers=auth_headers(customer)
    )
    assert response.status_code in {200, 503}, response.text
    if response.status_code == 503:
        assert "retry" in response.json()["detail"].lower() or "unavailable" in response.json()["detail"].lower()
    else:
        assert json.dumps(response.json())  # fallback answer is well-formed


def test_ai_status_reports_model_unavailable(client, db):
    customer = make_user(db, UserRole.CUSTOMER)
    response = client.get("/api/customer/ai/status", headers=auth_headers(customer))
    assert response.status_code == 200
    assert response.json()["model_available"] is False


def test_ai_endpoints_reject_other_roles(client, db):
    manager = make_user(db, UserRole.MANAGER)
    assert client.get("/api/customer/ai/status", headers=auth_headers(manager)).status_code == 403
