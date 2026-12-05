"""Session-cookie authentication dependencies for the four portals.

Every portal uses the same HTTP-only JWT cookie. A dependency decodes the
token, loads the user from the database, re-checks account state and the
password-change cut-off, and applies the portal's role rule:

* wrong role → 401 for customer/manager/chef (the frontend treats it as
  "signed out of this portal"), 403 for admin (an authenticated non-admin);
* manager/chef of a suspended restaurant → 403 whose detail mentions
  "suspended" (the frontend relies on that word);
* chef with a temporary password → 403 except on ``/api/chef/me`` and the
  change-password route.

The old import paths (``app.routers.auth.*_auth``) re-export these objects, so
``app.dependency_overrides`` keyed on either path keeps working.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import Cookie, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.core.security import decode_access_token, session_is_current
from app.db.database import get_db
from app.models.restaurant import Restaurant, RestaurantStatus
from app.models.user import AccountStatus, User, UserRole

ACCESS_COOKIE = "dinebook_access_token"
CHEF_PASSWORD_CHANGE_PATHS = frozenset({"/api/chef/me", "/api/auth/chef/change-password"})


def _decode_subject(token: str | None) -> tuple[dict[str, Any], uuid.UUID] | None:
    if not token:
        return None
    try:
        claims = decode_access_token(token)
        return claims, uuid.UUID(claims.get("sub"))
    except (ValueError, TypeError, AttributeError):
        return None


def _account_usable(user: User | None, claims: dict[str, Any]) -> bool:
    return (
        user is not None
        and user.status == AccountStatus.ACTIVE
        and user.is_active
        and user.email_verified
        and session_is_current(claims, user)
    )


def authenticate(token: str | None, db: Session, role: UserRole | None = None) -> tuple[User, dict[str, Any]] | None:
    """Return ``(user, claims)`` for a valid, active session, optionally of one role."""
    decoded = _decode_subject(token)
    if decoded is None:
        return None
    claims, user_id = decoded
    query = db.query(User).filter(User.id == user_id)
    if role is not None:
        query = query.filter(User.role == role)
    user = query.first()
    if user is None or not _account_usable(user, claims):
        return None
    return user, claims


def _restaurant_suspended(db: Session, manager_id: uuid.UUID | None) -> bool:
    if manager_id is None:
        return False
    restaurant_status = db.query(Restaurant.status).filter(Restaurant.manager_id == manager_id).scalar()
    return restaurant_status == RestaurantStatus.SUSPENDED


def current_customer(
    token: str | None = Cookie(default=None, alias=ACCESS_COOKIE),
    db: Session = Depends(get_db),
) -> User:
    """Return the signed-in, active customer for the request or raise 401/403."""
    session = authenticate(token, db, UserRole.CUSTOMER)
    if session is None:
        raise HTTPException(status_code=401, detail="Please sign in to continue.")
    customer, claims = session
    # Registration verification does not provide a verified email-change flow.
    customer.can_change_email = False  # type: ignore[attr-defined]
    customer.auth_method = claims.get("auth_method")  # type: ignore[attr-defined]
    customer.can_change_password = customer.auth_method != "google"  # type: ignore[attr-defined]
    return customer


def current_manager(
    token: str | None = Cookie(default=None, alias=ACCESS_COOKIE),
    db: Session = Depends(get_db),
) -> User:
    """Return the signed-in, active manager for the request or raise 401/403."""
    session = authenticate(token, db, UserRole.MANAGER)
    if session is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Please sign in as a manager to continue.")
    manager, _ = session
    if _restaurant_suspended(db, manager.id):
        raise HTTPException(
            status_code=403, detail="Your restaurant has been suspended. Please contact DineBook support."
        )
    return manager


def current_chef(
    token: str | None = Cookie(default=None, alias=ACCESS_COOKIE),
    db: Session = Depends(get_db),
    request: Request = None,  # type: ignore[assignment]  # optional when called directly (SSE auth)
) -> User:
    """Return the signed-in, active chef for the request or raise 401/403."""
    session = authenticate(token, db, UserRole.CHEF)
    if session is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Please sign in as a chef to continue.")
    chef, _ = session
    if _restaurant_suspended(db, chef.manager_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This restaurant has been suspended.")
    if chef.must_change_password and (request is None or request.url.path not in CHEF_PASSWORD_CHANGE_PATHS):
        raise HTTPException(status_code=403, detail="Change your temporary password before using the chef portal.")
    return chef


def require_admin(
    token: str | None = Cookie(default=None, alias=ACCESS_COOKIE),
    db: Session = Depends(get_db),
) -> User:
    """Return the signed-in platform administrator for the request or raise 401/403."""
    session = authenticate(token, db)
    if session is None:
        raise HTTPException(status_code=401, detail="Please sign in as an admin to continue.")
    user, _ = session
    # An authenticated session for another role may not use the administration
    # API; 403 keeps callers from treating it as an expired session.
    if user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Administrator privileges are required.")
    return user


current_admin = require_admin
