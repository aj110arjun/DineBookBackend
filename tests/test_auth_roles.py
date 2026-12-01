"""Login, session checks and role authorization for the four portals."""

from __future__ import annotations

import pytest

from app.dependencies.auth import ACCESS_COOKIE
from app.models.restaurant import RestaurantStatus
from app.models.user import AccountStatus, UserRole
from tests.factories import PASSWORD, auth_headers, make_restaurant, make_user

LOGIN_PATHS = {
    UserRole.CUSTOMER: "/api/auth/customer/login",
    UserRole.MANAGER: "/api/auth/manager/login",
    UserRole.CHEF: "/api/auth/chef/login",
    UserRole.ADMIN: "/api/auth/admin/login",
}
SESSION_PATHS = {
    UserRole.CUSTOMER: "/api/customer/me",
    UserRole.MANAGER: "/api/auth/manager/me",
    UserRole.CHEF: "/api/chef/me",
    UserRole.ADMIN: "/api/auth/admin/me",
}


@pytest.fixture
def accounts(db):
    manager = make_user(db, UserRole.MANAGER)
    make_restaurant(db, manager)
    return {
        UserRole.CUSTOMER: make_user(db, UserRole.CUSTOMER),
        UserRole.MANAGER: manager,
        UserRole.CHEF: make_user(db, UserRole.CHEF, manager_id=manager.id),
        UserRole.ADMIN: make_user(db, UserRole.ADMIN),
    }


@pytest.mark.parametrize("role", list(UserRole))
def test_login_sets_http_only_cookie_and_session_works(client, accounts, role):
    user = accounts[role]
    response = client.post(LOGIN_PATHS[role], json={"email": user.email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{ACCESS_COOKIE}=")
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie
    me = client.get(SESSION_PATHS[role])
    assert me.status_code == 200, me.text
    assert me.json()["email"] == user.email


@pytest.mark.parametrize("role", list(UserRole))
def test_wrong_password_is_401_with_generic_message(client, accounts, role):
    response = client.post(LOGIN_PATHS[role], json={"email": accounts[role].email, "password": "wrong-pass-1"})
    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid email or password."


@pytest.mark.parametrize("role", list(UserRole))
def test_session_endpoints_require_a_cookie(client, role):
    assert client.get(SESSION_PATHS[role]).status_code == 401


@pytest.mark.parametrize("role", list(UserRole))
def test_tampered_token_is_rejected(client, accounts, role):
    headers = auth_headers(accounts[role])
    headers["Cookie"] = headers["Cookie"][:-2] + ("AA" if not headers["Cookie"].endswith("AA") else "BB")
    assert client.get(SESSION_PATHS[role], headers=headers).status_code == 401


@pytest.mark.parametrize("caller", list(UserRole))
@pytest.mark.parametrize("portal", [UserRole.CUSTOMER, UserRole.MANAGER, UserRole.CHEF])
def test_other_roles_are_signed_out_of_customer_manager_chef_portals(client, accounts, caller, portal):
    status = client.get(SESSION_PATHS[portal], headers=auth_headers(accounts[caller])).status_code
    assert status == (200 if caller == portal else 401)


@pytest.mark.parametrize("caller", [UserRole.CUSTOMER, UserRole.MANAGER, UserRole.CHEF])
def test_admin_api_returns_403_for_other_authenticated_roles(client, accounts, caller):
    response = client.get("/api/auth/admin/me", headers=auth_headers(accounts[caller]))
    assert response.status_code == 403
    assert response.json()["detail"] == "Administrator privileges are required."


@pytest.mark.parametrize("path", ["/api/manager/floors", "/api/manager/reservations", "/api/manager/tables"])
def test_manager_routes_reject_customer_and_chef(client, accounts, path):
    for role in (UserRole.CUSTOMER, UserRole.CHEF):
        assert client.get(path, headers=auth_headers(accounts[role])).status_code == 401


def test_admin_routes_reject_manager(client, accounts):
    response = client.get(
        "/api/admin/restaurants/00000000-0000-0000-0000-000000000000/floors",
        headers=auth_headers(accounts[UserRole.MANAGER]),
    )
    assert response.status_code == 403


def test_suspended_restaurant_blocks_manager_and_chef_with_suspended_detail(client, db, accounts):
    manager = accounts[UserRole.MANAGER]
    from app.models.restaurant import Restaurant

    restaurant = db.query(Restaurant).filter(Restaurant.manager_id == manager.id).one()
    restaurant.status = RestaurantStatus.SUSPENDED
    db.commit()
    for role in (UserRole.MANAGER, UserRole.CHEF):
        response = client.get(SESSION_PATHS[role], headers=auth_headers(accounts[role]))
        assert response.status_code == 403
        assert "suspended" in response.json()["detail"].lower()


def test_deactivated_account_session_is_revoked(client, db, accounts):
    customer = accounts[UserRole.CUSTOMER]
    headers = auth_headers(customer)
    customer.status = AccountStatus.SUSPENDED if hasattr(AccountStatus, "SUSPENDED") else AccountStatus.REJECTED
    db.commit()
    assert client.get("/api/customer/me", headers=headers).status_code == 401


def test_password_change_invalidates_older_tokens(client, db, accounts):
    from datetime import datetime, timedelta, timezone

    customer = accounts[UserRole.CUSTOMER]
    headers = auth_headers(customer)
    customer.password_changed_at = datetime.now(timezone.utc) + timedelta(seconds=5)
    db.commit()
    assert client.get("/api/customer/me", headers=headers).status_code == 401


def test_chef_with_temporary_password_is_limited_to_me(client, db, accounts):
    chef = accounts[UserRole.CHEF]
    chef.must_change_password = True
    db.commit()
    headers = auth_headers(chef)
    assert client.get("/api/chef/me", headers=headers).status_code == 200
    response = client.get("/api/chef/floors", headers=headers)
    assert response.status_code == 403


def test_logout_clears_cookie(client, accounts):
    response = client.post("/api/auth/logout", headers=auth_headers(accounts[UserRole.CUSTOMER]))
    assert response.status_code == 200
    assert f'{ACCESS_COOKIE}=""' in response.headers["set-cookie"]


def test_unverified_customer_cannot_sign_in(client, db):
    customer = make_user(db, UserRole.CUSTOMER, email_verified=False)
    response = client.post(LOGIN_PATHS[UserRole.CUSTOMER], json={"email": customer.email, "password": PASSWORD})
    assert response.status_code == 403
