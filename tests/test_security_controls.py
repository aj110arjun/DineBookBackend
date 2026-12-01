"""Cross-cutting controls: API route contract, CSRF origin guard, headers, settings safety."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.main import app
from app.models.user import UserRole
from tests.factories import auth_headers, make_user

ROUTES_FIXTURE = Path(__file__).parent / "fixtures" / "api_routes.json"


def test_route_contract_is_unchanged():
    """Every METHOD+path the API exposed before the refactor still exists (frontend contract)."""
    expected = set(json.loads(ROUTES_FIXTURE.read_text()))
    actual = {f"{method.upper()} {path}" for path, ops in app.openapi()["paths"].items() for method in ops}
    assert expected - actual == set(), "routes removed"
    assert actual - expected == set(), "new routes: update tests/fixtures/api_routes.json deliberately"


def test_state_changing_request_from_foreign_origin_is_403(client):
    response = client.post(
        "/api/auth/customer/login",
        json={"email": "a@example.com", "password": "x"},
        headers={"Origin": "https://evil.example"},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "Request origin is not allowed."


def test_cross_site_fetch_metadata_is_403(client):
    response = client.post("/api/auth/logout", headers={"Sec-Fetch-Site": "cross-site"})
    assert response.status_code == 403


def test_trusted_origin_passes_and_gets_cors_headers(client):
    response = client.post("/api/auth/logout", headers={"Origin": "http://localhost:5173"})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert response.headers["access-control-allow-credentials"] == "true"


def test_security_headers_and_no_store_on_api(client):
    response = client.get("/api/health")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-request-id"]


def test_oversized_json_body_is_413(client):
    response = client.post(
        "/api/auth/customer/login",
        content=b"{" + b" " * (1024 * 1024 + 10) + b"}",
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413


def test_unsupported_method_is_405(client):
    assert client.request("TRACE", "/api/health").status_code == 405


def test_manual_wallet_topup_is_disabled_in_production(client, db, monkeypatch):
    from app.core.config import settings

    customer = make_user(db, UserRole.CUSTOMER)
    monkeypatch.setattr(settings, "app_env", "production")
    response = client.post(
        "/api/customer/wallet/manual-topup", json={"amount": "100.00"}, headers=auth_headers(customer)
    )
    assert response.status_code == 403
    monkeypatch.setattr(settings, "app_env", "development")
    assert (
        client.post(
            "/api/customer/wallet/manual-topup", json={"amount": "100.00"}, headers=auth_headers(customer)
        ).status_code
        == 200
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"jwt_secret_key": "development-only-change-this-secret", "auth_cookie_secure": True},
        {"jwt_secret_key": "short", "auth_cookie_secure": True},
        {"jwt_secret_key": "x" * 40, "auth_cookie_secure": False},
        {"jwt_secret_key": "x" * 40, "auth_cookie_secure": True, "ollama_base_url": "http://10.0.0.5:11434"},
    ],
)
def test_unsafe_production_settings_refuse_to_load(overrides):
    with pytest.raises(ValidationError):
        Settings(
            app_env="production",
            database_url="postgresql://x@localhost/db",
            frontend_url="https://dinebook.example",
            **overrides,
        )


def test_safe_production_settings_load_and_hide_secrets():
    loaded = Settings(
        app_env="production",
        database_url="postgresql://x@localhost/db",
        frontend_url="https://dinebook.example",
        jwt_secret_key="x" * 40,
        auth_cookie_secure=True,
        razorpay_key_secret="rzp-secret-value",
    )
    assert loaded.is_production
    assert "rzp-secret-value" not in repr(loaded) and "x" * 40 not in repr(loaded)
